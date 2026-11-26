#!/usr/bin/env python3
"""
Chronicle Vault — Watermarked Incremental Sync Engine (`v2.1.0`, Hermes + AGY).

Safely syncs recently modified sessions across:
  - ~/.hermes/state.db (main)
  - ~/.hermes/profiles/*/state.db (all profiles)
  - ~/.hermes/webchat/history.jsonl
  - ~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl
  - ~/.gemini/antigravity-cli/history.jsonl
  - memory_snapshots (USER.md, MEMORY.md, SOUL.md, GEMINI.md)

Key guarantees:
  - Ingest-time secret redaction before DB & FTS5 storage (preserving `has_secrets=1`)
  - `0700` data dir & `0600` SQLite DB permissions
  - Per-source watermarks (`sync_watermarks`) — 0 delete/reinsert churn on unchanged runs
  - Incremental FTS5 updates (eliminating full-table 420 MB rebuilds)
  - `ON CONFLICT DO UPDATE` preserving friction scores + targeted analyzer/categorizer/continuity
  - Cross-process `fcntl.flock` exclusion shared with `cli.py` and `:8161` server
  - Strict symlink rejection, path containment, file/line byte caps, and non-dict JSON guards
"""

import argparse
import glob
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple, Union

sys.path.insert(0, str(Path(__file__).resolve().parent))

from analyzer import analyze_conversations
from categorizer import categorize_conversations
from continuity import mine_continuity_items
from db import (
    SyncLockError,
    acquire_sync_lock,
    commit_with_retry,
    enforce_db_permissions,
    get_conn,
    has_secrets,
    init_db,
    prune_sync_runs,
    redact_existing_secrets,
    redact_secrets,
    resolve_db_path,
)
import ingest as ingest_mod
from ingest import (
    MAX_LINE_BYTES,
    MAX_TRANSCRIPT_BYTES,
    build_hermes_messages,
    clip_content,
    extract_project_name,
    is_safe_source_file,
    load_agy_summaries,
    parse_agy_transcript_file,
    parse_iso_ts,
    redact_and_flag,
    ts_to_hour,
    ts_to_iso,
    upsert_conversation_and_messages,
)

HOME = Path.home()
HERMES_DIR = HOME / ".hermes"
AGY_DIR = HOME / ".gemini" / "antigravity-cli"


def validate_hours(hours: float) -> float:
    try:
        val = float(hours)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid --hours value: {hours!r}") from exc
    if math.isnan(val) or math.isinf(val) or val < 0.0:
        raise ValueError(f"--hours must be a finite non-negative number, got {hours!r}")
    return val


def _load_watermarks(conn: Optional[sqlite3.Connection]) -> Dict[str, dict]:
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT source_key, mtime_ns, file_size, last_msg_id, content_hash FROM sync_watermarks"
        ).fetchall()
        return {r["source_key"]: dict(r) for r in rows}
    except sqlite3.OperationalError:
        return {}


def _load_existing_convs(conn: Optional[sqlite3.Connection]) -> Set[str]:
    if conn is None:
        return set()
    try:
        return {r[0] for r in conn.execute("SELECT id FROM conversations").fetchall()}
    except sqlite3.OperationalError:
        return set()


def _upsert_watermark(
    conn: sqlite3.Connection,
    source_key: str,
    mtime_ns: int,
    file_size: int,
    last_msg_id: int = 0,
    content_hash: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO sync_watermarks (source_key, mtime_ns, file_size, last_msg_id, content_hash, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_key) DO UPDATE SET
            mtime_ns=excluded.mtime_ns,
            file_size=excluded.file_size,
            last_msg_id=excluded.last_msg_id,
            content_hash=excluded.content_hash,
            updated_at=excluded.updated_at
        """,
        (source_key, int(mtime_ns), int(file_size), int(last_msg_id), content_hash, time.time()),
    )


def _refresh_source_totals(
    conn: sqlite3.Connection,
    source_id: str,
    family: str,
    subtype: str,
    label: str,
    path_str: str,
) -> None:
    totals = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(total_messages), 0) FROM conversations WHERE source_id = ?",
        (source_id,),
    ).fetchone()
    conn.execute(
        """
        INSERT OR REPLACE INTO sources (id, family, subtype, label, path, conversations_count, messages_count, last_synced_at, status)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            source_id,
            family,
            subtype,
            label,
            path_str,
            totals[0],
            totals[1],
            datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "ok",
        ),
    )


def _sync_recent_hermes_db(
    conn: Optional[sqlite3.Connection],
    db_path: Path,
    base_dir: Path,
    profile_label: str,
    cutoff: float,
    watermarks: Dict[str, dict],
    existing_convs: Set[str],
    dry_run: bool,
    errors: List[str],
) -> dict:
    source_id = f"hermes:{profile_label}"
    res = {
        "source_id": source_id,
        "conversations": 0,
        "messages": 0,
        "unchanged_skipped": 0,
        "skipped_files": 0,
        "changed_ids": [],
    }
    if not db_path.exists():
        return res

    ok, reason = is_safe_source_file(db_path, base_dir, max_bytes=None)
    if not ok:
        msg = f"Skipped {source_id} ({db_path.name}): {reason}"
        print(f"Warning: {msg}", file=sys.stderr)
        errors.append(msg)
        res["skipped_files"] += 1
        return res

    src = None
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
        src.row_factory = sqlite3.Row
        scur = src.cursor()
        scur.execute(
            """
            SELECT DISTINCT s.*
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id AND m.timestamp >= ?
            WHERE COALESCE(s.started_at, 0) >= ?
               OR COALESCE(s.ended_at, 0) >= ?
               OR m.id IS NOT NULL
            ORDER BY s.started_at DESC
            """,
            (cutoff, cutoff, cutoff),
        )
        sessions = scur.fetchall()
        if not sessions:
            return res

        # Batch fetch watermark stats (msg count, max message id, max timestamp) for all candidate sessions
        raw_ids = [str(dict(s).get("id", "")) for s in sessions if dict(s).get("id")]
        msg_stats: Dict[str, Tuple[int, int, float]] = {}
        chunk_size = 400
        for i in range(0, len(raw_ids), chunk_size):
            chunk = raw_ids[i : i + chunk_size]
            ph = ",".join("?" for _ in chunk)
            for row in scur.execute(
                f"SELECT session_id, COUNT(*) AS cnt, COALESCE(MAX(id), 0) AS max_id, COALESCE(MAX(timestamp), 0) AS max_ts FROM messages WHERE session_id IN ({ph}) GROUP BY session_id",
                chunk,
            ).fetchall():
                msg_stats[str(row["session_id"])] = (
                    int(row["cnt"] or 0),
                    int(row["max_id"] or 0),
                    float(row["max_ts"] or 0.0),
                )

        for s in sessions:
            sdict = dict(s)
            raw_id = str(sdict.get("id", ""))
            if not raw_id:
                continue
            m_cnt, max_msg_id, max_msg_ts = msg_stats.get(raw_id, (0, 0, 0.0))
            if m_cnt == 0:
                continue

            conv_id = f"hermes:{profile_label}:{raw_id}"
            started_at = float(sdict.get("started_at") or 0)
            ended_at = max(float(sdict.get("ended_at") or started_at or 0), max_msg_ts)
            wm_mtime_ns = int(ended_at * 1_000_000)

            wm = watermarks.get(conv_id)
            if (
                wm is not None
                and conv_id in existing_convs
                and int(wm.get("last_msg_id") or 0) == max_msg_id
                and int(wm.get("file_size") or 0) == m_cnt
                and int(wm.get("mtime_ns") or 0) == wm_mtime_ns
            ):
                res["unchanged_skipped"] += 1
                continue

            if dry_run:
                res["conversations"] += 1
                res["messages"] += m_cnt
                res["changed_ids"].append(conv_id)
                continue

            scur.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC",
                (raw_id,),
            )
            rows = scur.fetchall()
            if not rows:
                continue

            channel = str(sdict.get("source") or "cli")
            title = str(sdict.get("title") or "").strip()
            model = str(sdict.get("model") or "")
            cwd = str(sdict.get("cwd") or "")
            parent_id = str(sdict.get("parent_session_id") or "")
            in_tok = int(sdict.get("input_tokens") or 0)
            out_tok = int(sdict.get("output_tokens") or 0)

            (
                msg_batch,
                started_at,
                ended_at_calc,
                user_turns,
                assistant_turns,
                tool_turns,
                first_user_preview,
                conv_has_secrets,
            ) = build_hermes_messages(conv_id, rows, model, started_at, ended_at)

            if not title:
                title = (
                    first_user_preview[:90]
                    if first_user_preview
                    else f"Hermes {channel} ({raw_id[:16]})"
                )
            title, t_sec = redact_and_flag(title)
            first_user_preview, p_sec = redact_and_flag(first_user_preview)
            if t_sec or p_sec:
                conv_has_secrets = 1

            project = extract_project_name(cwd, f"{title} {first_user_preview}")
            conv_tuple = (
                conv_id,
                raw_id,
                source_id,
                "hermes",
                profile_label,
                channel,
                title,
                first_user_preview,
                model,
                cwd,
                project,
                parent_id,
                started_at,
                ended_at_calc,
                ts_to_iso(started_at),
                ts_to_hour(started_at),
                user_turns,
                assistant_turns,
                tool_turns,
                len(msg_batch),
                in_tok,
                out_tok,
                conv_has_secrets,
            )
            upsert_conversation_and_messages(conn, conv_tuple, msg_batch, incremental_fts=True)
            _upsert_watermark(conn, conv_id, wm_mtime_ns, m_cnt, last_msg_id=max_msg_id)
            existing_convs.add(conv_id)
            res["conversations"] += 1
            res["messages"] += len(msg_batch)
            res["changed_ids"].append(conv_id)

        if not dry_run and conn is not None and res["conversations"] > 0:
            _refresh_source_totals(
                conn,
                source_id,
                "hermes",
                "main" if profile_label == "main" else "profile",
                f"Hermes ({profile_label})",
                str(db_path),
            )
            commit_with_retry(conn)
    except Exception as exc:
        msg = f"Error reading {source_id}: {exc}"
        print(f"Warning: {msg}", file=sys.stderr)
        errors.append(msg)
        res["skipped_files"] += 1
    finally:
        if src is not None:
            src.close()

    return res


def _sync_recent_hermes_webchat(
    conn: Optional[sqlite3.Connection],
    hermes_dir: Path,
    cutoff: float,
    watermarks: Dict[str, dict],
    existing_convs: Set[str],
    dry_run: bool,
    errors: List[str],
) -> dict:
    path = hermes_dir / "webchat" / "history.jsonl"
    source_id = "hermes:webchat"
    wm_key = "file:hermes:webchat"
    res = {
        "source_id": source_id,
        "conversations": 0,
        "messages": 0,
        "unchanged_skipped": 0,
        "skipped_files": 0,
        "changed_ids": [],
    }
    if not path.exists():
        return res

    ok, reason = is_safe_source_file(path, hermes_dir, max_bytes=MAX_TRANSCRIPT_BYTES)
    if not ok:
        msg = f"Skipped {source_id}: {reason}"
        print(f"Warning: {msg}", file=sys.stderr)
        errors.append(msg)
        res["skipped_files"] += 1
        return res

    try:
        st = path.stat()
    except OSError as exc:
        errors.append(f"Stat failed for {source_id}: {exc}")
        res["skipped_files"] += 1
        return res

    wm = watermarks.get(wm_key)
    if wm is not None and int(wm.get("mtime_ns") or 0) == st.st_mtime_ns and int(wm.get("file_size") or 0) == st.st_size:
        res["unchanged_skipped"] += 1
        return res

    # If file already synced at least once before and hasn't changed within cutoff, skip;
    # if never watermarked before, ingest so previously stale webchat catches up!
    if wm is not None and st.st_mtime < cutoff:
        res["unchanged_skipped"] += 1
        return res

    sessions: Dict[str, List[dict]] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if len(line.encode("utf-8", errors="ignore")) > MAX_LINE_BYTES:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                sid = str(obj.get("session_id") or obj.get("conversation_id") or "webchat-default")
                sessions.setdefault(sid, []).append(obj)
    except Exception as exc:
        msg = f"Error reading {source_id}: {exc}"
        print(f"Warning: {msg}", file=sys.stderr)
        errors.append(msg)
        res["skipped_files"] += 1
        return res

    for sid, items in sessions.items():
        conv_id = f"hermes:webchat:{sid}"
        if dry_run:
            res["conversations"] += 1
            res["messages"] += len(items)
            res["changed_ids"].append(conv_id)
            continue

        msg_batch = []
        started = 0.0
        ended = 0.0
        u_turns = a_turns = 0
        preview = ""
        conv_sec = 0
        for seq, it in enumerate(items):
            role = str(it.get("role") or "user").lower()
            if role not in ("user", "assistant", "tool", "system"):
                role = "user"
            clipped = clip_content(it.get("content") or it.get("message") or it.get("text") or "", role)
            content, sec = redact_and_flag(clipped)
            if sec:
                conv_sec = 1
            try:
                ts = float(it.get("timestamp") or 0)
            except Exception:
                ts = 0.0
            if ts > 1e12:
                ts = ts / 1000.0
            if not ts and it.get("created_at"):
                ts = parse_iso_ts(it["created_at"])
            if ts and (not started or ts < started):
                started = ts
            if ts > ended:
                ended = ts
            if role == "user":
                u_turns += 1
                if not preview and content.strip():
                    preview = content.strip().replace("\n", " ")[:220]
            elif role == "assistant":
                a_turns += 1
            msg_batch.append(
                (
                    conv_id,
                    seq,
                    role,
                    content,
                    "",
                    "",
                    str(it.get("model") or ""),
                    ts,
                    ts_to_iso(ts),
                    0,
                    len(content),
                    sec,
                    "[]",
                )
            )
        if not msg_batch:
            continue
        title = preview[:90] if preview else f"Hermes Webchat ({sid[:16]})"
        title, t_sec = redact_and_flag(title)
        preview, p_sec = redact_and_flag(preview)
        if t_sec or p_sec:
            conv_sec = 1
        conv_tuple = (
            conv_id,
            sid,
            source_id,
            "hermes",
            "webchat",
            "webchat",
            title,
            preview,
            "",
            "",
            extract_project_name("", preview),
            "",
            started,
            ended,
            ts_to_iso(started),
            ts_to_hour(started),
            u_turns,
            a_turns,
            0,
            len(msg_batch),
            0,
            0,
            conv_sec,
        )
        upsert_conversation_and_messages(conn, conv_tuple, msg_batch, incremental_fts=True)
        existing_convs.add(conv_id)
        res["conversations"] += 1
        res["messages"] += len(msg_batch)
        res["changed_ids"].append(conv_id)

    if not dry_run and conn is not None:
        _upsert_watermark(conn, wm_key, st.st_mtime_ns, st.st_size)
        if res["conversations"] > 0:
            _refresh_source_totals(conn, source_id, "hermes", "webchat", "Hermes Webchat", str(path))
        commit_with_retry(conn)

    return res


def _sync_recent_agy_transcripts(
    conn: Optional[sqlite3.Connection],
    agy_dir: Path,
    cutoff: float,
    watermarks: Dict[str, dict],
    existing_convs: Set[str],
    dry_run: bool,
    errors: List[str],
) -> dict:
    source_id = "agy:transcripts"
    res = {
        "source_id": source_id,
        "conversations": 0,
        "messages": 0,
        "unchanged_skipped": 0,
        "skipped_files": 0,
        "skipped_lines": 0,
        "changed_ids": [],
    }
    pattern = str(agy_dir / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")
    all_files = sorted(glob.glob(pattern))
    if not all_files:
        return res

    summaries = load_agy_summaries(agy_dir)

    for fpath in all_files:
        p = Path(fpath)
        ok, reason = is_safe_source_file(p, agy_dir, max_bytes=MAX_TRANSCRIPT_BYTES)
        if not ok:
            msg = f"Skipped AGY transcript ({p.parent.parent.parent.name}): {reason}"
            print(f"Warning: {msg}", file=sys.stderr)
            errors.append(msg)
            res["skipped_files"] += 1
            continue

        try:
            st = p.stat()
        except OSError as exc:
            msg = f"Stat failed for {p.name}: {exc}"
            print(f"Warning: {msg}", file=sys.stderr)
            errors.append(msg)
            res["skipped_files"] += 1
            continue

        if st.st_mtime < cutoff:
            continue

        raw_id = p.parent.parent.parent.name
        conv_id = f"agy:{raw_id}"
        wm = watermarks.get(conv_id)
        if (
            wm is not None
            and conv_id in existing_convs
            and int(wm.get("mtime_ns") or 0) == st.st_mtime_ns
            and int(wm.get("file_size") or 0) == st.st_size
        ):
            res["unchanged_skipped"] += 1
            continue

        try:
            msg_batch, meta, pstats = parse_agy_transcript_file(
                p, conv_id, max_line_bytes=MAX_LINE_BYTES
            )
            res["skipped_lines"] += pstats.get("skipped_lines", 0)
        except Exception as exc:
            msg = f"Failed parsing AGY transcript {raw_id}: {exc}"
            print(f"Warning: {msg}", file=sys.stderr)
            errors.append(msg)
            res["skipped_files"] += 1
            continue

        if not msg_batch:
            continue

        if dry_run:
            res["conversations"] += 1
            res["messages"] += len(msg_batch)
            res["changed_ids"].append(conv_id)
            continue

        smeta = summaries.get(raw_id, {})
        title = str(smeta.get("title") or "").strip()
        if not title:
            title = (
                meta["first_user_preview"][:90]
                if meta["first_user_preview"]
                else f"AGY Session ({raw_id[:12]})"
            )
        preview = str(smeta.get("preview") or meta["first_user_preview"] or "").strip()[:240]
        title, t_sec = redact_and_flag(title)
        preview, p_sec = redact_and_flag(preview)
        conv_sec = 1 if (meta["conv_sec"] or t_sec or p_sec) else 0

        workspace = str(smeta.get("workspace_uris") or "")
        parent_id = str(smeta.get("parent_conversation_id") or "")
        depth = int(smeta.get("nesting_depth") or 0)
        channel = "subagent" if depth > 0 or parent_id else "transcript"
        project = extract_project_name(workspace, f"{title} {preview}")

        conv_tuple = (
            conv_id,
            raw_id,
            source_id,
            "agy",
            "agy-cli",
            channel,
            title,
            preview,
            meta["last_model"],
            workspace,
            project,
            parent_id,
            meta["started"],
            meta["ended"],
            ts_to_iso(meta["started"]),
            ts_to_hour(meta["started"]),
            meta["u_turns"],
            meta["a_turns"],
            meta["t_turns"],
            len(msg_batch),
            meta["in_tok"],
            meta["out_tok"],
            conv_sec,
        )
        upsert_conversation_and_messages(conn, conv_tuple, msg_batch, incremental_fts=True)
        _upsert_watermark(conn, conv_id, st.st_mtime_ns, st.st_size)
        existing_convs.add(conv_id)
        res["conversations"] += 1
        res["messages"] += len(msg_batch)
        res["changed_ids"].append(conv_id)

    if not dry_run and conn is not None and res["conversations"] > 0:
        _refresh_source_totals(
            conn,
            source_id,
            "agy",
            "transcript",
            "AGY Transcripts",
            str(agy_dir / "brain"),
        )
        commit_with_retry(conn)

    return res


def _sync_recent_agy_history(
    conn: Optional[sqlite3.Connection],
    agy_dir: Path,
    cutoff: float,
    watermarks: Dict[str, dict],
    existing_convs: Set[str],
    dry_run: bool,
    errors: List[str],
) -> dict:
    path = agy_dir / "history.jsonl"
    source_id = "agy:history"
    wm_key = "file:agy:history"
    res = {
        "source_id": source_id,
        "conversations": 0,
        "messages": 0,
        "unchanged_skipped": 0,
        "skipped_files": 0,
        "changed_ids": [],
    }
    if not path.exists():
        return res

    ok, reason = is_safe_source_file(path, agy_dir, max_bytes=MAX_TRANSCRIPT_BYTES)
    if not ok:
        msg = f"Skipped {source_id}: {reason}"
        print(f"Warning: {msg}", file=sys.stderr)
        errors.append(msg)
        res["skipped_files"] += 1
        return res

    try:
        st = path.stat()
    except OSError as exc:
        errors.append(f"Stat failed for {source_id}: {exc}")
        res["skipped_files"] += 1
        return res

    wm = watermarks.get(wm_key)
    if wm is not None and int(wm.get("mtime_ns") or 0) == st.st_mtime_ns and int(wm.get("file_size") or 0) == st.st_size:
        res["unchanged_skipped"] += 1
        return res

    if wm is not None and st.st_mtime < cutoff:
        res["unchanged_skipped"] += 1
        return res

    existing_raw = set()
    if conn is not None:
        try:
            existing_raw = {
                r[0]
                for r in conn.execute(
                    "SELECT raw_id FROM conversations WHERE family='agy' AND source_id='agy:transcripts'"
                ).fetchall()
            }
        except sqlite3.OperationalError:
            existing_raw = set()

    summaries = load_agy_summaries(agy_dir)
    grouped: Dict[str, List[dict]] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if len(line.encode("utf-8", errors="ignore")) > MAX_LINE_BYTES:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") == "slash_command":
                    continue
                text = str(obj.get("display") or "").strip()
                if not text or text.startswith("/"):
                    continue
                cid = str(obj.get("conversationId") or "").strip()
                if cid and cid in existing_raw:
                    continue
                try:
                    ts = float(obj.get("timestamp") or 0)
                except Exception:
                    ts = 0.0
                if ts > 1e12:
                    ts = ts / 1000.0
                key = (
                    cid
                    if cid
                    else f"prompts-{datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d') if ts else 'undated'}"
                )
                grouped.setdefault(key, []).append(
                    {"text": text, "ts": ts, "workspace": str(obj.get("workspace") or "")}
                )
    except Exception as exc:
        msg = f"Error reading {source_id}: {exc}"
        print(f"Warning: {msg}", file=sys.stderr)
        errors.append(msg)
        res["skipped_files"] += 1
        return res

    for key, items in grouped.items():
        conv_id = f"agy:hist:{key}"
        if dry_run:
            res["conversations"] += 1
            res["messages"] += len(items)
            res["changed_ids"].append(conv_id)
            continue

        smeta = summaries.get(key, {})
        msg_batch = []
        started = min((i["ts"] for i in items if i["ts"]), default=0.0)
        ended = max((i["ts"] for i in items if i["ts"]), default=started)
        workspace = items[0].get("workspace") or str(smeta.get("workspace_uris") or "")
        conv_sec = 0

        for seq, it in enumerate(items):
            clipped = clip_content(it["text"], "user")
            txt, sec = redact_and_flag(clipped)
            if sec:
                conv_sec = 1
            msg_batch.append(
                (
                    conv_id,
                    seq,
                    "user",
                    txt,
                    "",
                    "",
                    "",
                    it["ts"],
                    ts_to_iso(it["ts"]),
                    0,
                    len(txt),
                    sec,
                    "[]",
                )
            )
        if not msg_batch:
            continue
        preview_raw = msg_batch[0][3].replace("\n", " ")[:220]
        title_raw = str(smeta.get("title") or "").strip() or preview_raw[:90]
        title, t_sec = redact_and_flag(title_raw)
        preview, p_sec = redact_and_flag(preview_raw)
        if t_sec or p_sec:
            conv_sec = 1

        conv_tuple = (
            conv_id,
            key,
            source_id,
            "agy",
            "agy-cli",
            "history",
            title,
            preview,
            "",
            workspace,
            extract_project_name(workspace, title),
            "",
            started,
            ended,
            ts_to_iso(started),
            ts_to_hour(started),
            len(msg_batch),
            0,
            0,
            len(msg_batch),
            0,
            0,
            conv_sec,
        )
        upsert_conversation_and_messages(conn, conv_tuple, msg_batch, incremental_fts=True)
        existing_convs.add(conv_id)
        res["conversations"] += 1
        res["messages"] += len(msg_batch)
        res["changed_ids"].append(conv_id)

    if not dry_run and conn is not None:
        _upsert_watermark(conn, wm_key, st.st_mtime_ns, st.st_size)
        if res["conversations"] > 0:
            _refresh_source_totals(conn, source_id, "agy", "history", "AGY Prompt History", str(path))
        commit_with_retry(conn)

    return res


def _sync_memory_snapshots(
    conn: Optional[sqlite3.Connection],
    hermes_dir: Path,
    home_dir: Path,
    watermarks: Dict[str, dict],
    dry_run: bool,
    errors: List[str],
) -> Tuple[int, int]:
    files = [
        ("hermes:USER.md", "Hermes USER.md", hermes_dir / "memories" / "USER.md", hermes_dir),
        ("hermes:MEMORY.md", "Hermes MEMORY.md", hermes_dir / "memories" / "MEMORY.md", hermes_dir),
        ("hermes:SOUL.md", "Hermes SOUL.md", hermes_dir / "SOUL.md", hermes_dir),
        ("agy:GEMINI.md", "AGY GEMINI.md", home_dir / ".gemini" / "config" / "GEMINI.md", home_dir / ".gemini"),
    ]
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    updated = 0
    unchanged = 0
    for sid, label, path, base in files:
        if not path.exists():
            continue
        ok, reason = is_safe_source_file(path, base, max_bytes=4 * 1024 * 1024)
        if not ok:
            errors.append(f"Skipped memory snapshot {sid}: {reason}")
            continue
        try:
            st = path.stat()
        except OSError as exc:
            errors.append(f"Stat failed for snapshot {sid}: {exc}")
            continue
        wm_key = f"snap:{sid}"
        wm = watermarks.get(wm_key)
        if wm is not None and int(wm.get("mtime_ns") or 0) == st.st_mtime_ns and int(wm.get("file_size") or 0) == st.st_size:
            unchanged += 1
            continue
        if dry_run:
            updated += 1
            continue
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            safe = redact_secrets(raw) if has_secrets(raw) else raw
            conn.execute(
                "INSERT OR REPLACE INTO memory_snapshots (id, source_label, path, content, captured_at) VALUES (?,?,?,?,?)",
                (sid, label, str(path), safe, now),
            )
            _upsert_watermark(conn, wm_key, st.st_mtime_ns, st.st_size)
            updated += 1
        except Exception as exc:
            errors.append(f"Failed reading snapshot {sid}: {exc}")

    if not dry_run and conn is not None and updated > 0:
        commit_with_retry(conn)
    return updated, unchanged


def sync_recent(
    hours: float = 24,
    *,
    dry_run: bool = False,
    db_path: Optional[Union[str, Path]] = None,
    lock_file: Optional[Union[str, Path]] = None,
    lock_timeout: float = 0.0,
) -> dict:
    """
    Incrementally sync Hermes (main + profiles + webchat) + AGY (transcripts + history)
    + memory snapshots modified within the last `hours`, skipping unchanged sources via
    `sync_watermarks` and updating FTS5 + friction/categorization/continuity incrementally.
    """
    validated_hours = validate_hours(hours)
    t0 = time.monotonic()
    cutoff = time.time() - (validated_hours * 3600.0)
    started_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    try:
        lock_ctx = acquire_sync_lock(lock_file, timeout=lock_timeout)
        lock_ctx.__enter__()
    except SyncLockError as exc:
        print(f"Warning: {exc}", file=sys.stderr)
        return {
            "status": "locked",
            "locked": True,
            "dry_run": dry_run,
            "hours": validated_hours,
            "elapsed_seconds": round(time.monotonic() - t0, 3),
            "total_conversations": 0,
            "total_messages": 0,
            "unchanged_skipped": 0,
            "skipped_files": 0,
            "errors": [str(exc)],
            "summary": f"Skipped incremental sync: {exc}",
        }

    conn: Optional[sqlite3.Connection] = None
    run_id: Optional[int] = None
    errors: List[str] = []

    try:
        target_db = resolve_db_path(db_path)
        if dry_run:
            if target_db.exists():
                conn = get_conn(readonly=True, db_path=target_db)
            else:
                conn = None
        else:
            conn = init_db(db_path=target_db)
            cur = conn.execute(
                "INSERT INTO sync_runs (started_at, status) VALUES (?, 'running')",
                (started_iso,),
            )
            run_id = cur.lastrowid
            commit_with_retry(conn)

        watermarks = _load_watermarks(conn)
        existing_convs = _load_existing_convs(conn)

        # Resolve directories (respecting monkeypatches on hermes_hook OR ingest)
        hermes_dir = HERMES_DIR
        agy_dir = AGY_DIR
        home_dir = HOME

        changed_ids: List[str] = []
        h_convs = h_msgs = 0
        a_convs = a_msgs = 0
        unchanged_skipped = 0
        skipped_files = 0
        skipped_lines = 0
        profiles_synced: List[str] = []

        # 1. Hermes main DB
        r_main = _sync_recent_hermes_db(
            conn, hermes_dir / "state.db", hermes_dir, "main", cutoff, watermarks, existing_convs, dry_run, errors
        )
        h_convs += r_main["conversations"]
        h_msgs += r_main["messages"]
        unchanged_skipped += r_main["unchanged_skipped"]
        skipped_files += r_main["skipped_files"]
        changed_ids.extend(r_main["changed_ids"])
        if r_main["conversations"] > 0:
            profiles_synced.append("main")

        # 2. All Hermes profile DBs
        for pdb in sorted(glob.glob(str(hermes_dir / "profiles" / "*" / "state.db"))):
            p = Path(pdb)
            pname = p.parent.name
            r_prof = _sync_recent_hermes_db(
                conn, p, hermes_dir, pname, cutoff, watermarks, existing_convs, dry_run, errors
            )
            h_convs += r_prof["conversations"]
            h_msgs += r_prof["messages"]
            unchanged_skipped += r_prof["unchanged_skipped"]
            skipped_files += r_prof["skipped_files"]
            changed_ids.extend(r_prof["changed_ids"])
            if r_prof["conversations"] > 0:
                profiles_synced.append(pname)

        # 3. Hermes webchat
        r_web = _sync_recent_hermes_webchat(
            conn, hermes_dir, cutoff, watermarks, existing_convs, dry_run, errors
        )
        h_convs += r_web["conversations"]
        h_msgs += r_web["messages"]
        unchanged_skipped += r_web["unchanged_skipped"]
        skipped_files += r_web["skipped_files"]
        changed_ids.extend(r_web["changed_ids"])

        # 4. AGY transcripts
        r_agy = _sync_recent_agy_transcripts(
            conn, agy_dir, cutoff, watermarks, existing_convs, dry_run, errors
        )
        a_convs += r_agy["conversations"]
        a_msgs += r_agy["messages"]
        unchanged_skipped += r_agy["unchanged_skipped"]
        skipped_files += r_agy["skipped_files"]
        skipped_lines += r_agy["skipped_lines"]
        changed_ids.extend(r_agy["changed_ids"])

        # 5. AGY history.jsonl
        r_hist = _sync_recent_agy_history(
            conn, agy_dir, cutoff, watermarks, existing_convs, dry_run, errors
        )
        a_convs += r_hist["conversations"]
        a_msgs += r_hist["messages"]
        unchanged_skipped += r_hist["unchanged_skipped"]
        skipped_files += r_hist["skipped_files"]
        changed_ids.extend(r_hist["changed_ids"])

        # 6. Memory snapshots
        snaps_updated, snaps_unchanged = _sync_memory_snapshots(
            conn, hermes_dir, home_dir, watermarks, dry_run, errors
        )
        unchanged_skipped += snaps_unchanged

        total_convs = h_convs + a_convs
        total_msgs = h_msgs + a_msgs

        analyzed_res = {"analyzed": 0, "nonzero_friction": 0}
        cat_res = {"total_categorized": 0}
        cont_res = {"unfinished_open": 0, "innovation_open": 0, "total_items": 0}

        if not dry_run and conn is not None:
            if changed_ids:
                analyzed_res = analyze_conversations(conn, changed_ids)
                cat_res = categorize_conversations(conn, changed_ids)
                cont_res = mine_continuity_items(conn=conn, conv_ids=changed_ids)

            finished_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            summary = (
                f"Incremental sync ({validated_hours:g}h): {total_convs} changed conversations "
                f"({h_convs} Hermes, {a_convs} AGY), {total_msgs} messages, "
                f"{unchanged_skipped} unchanged skipped, {snaps_updated} snapshots updated."
            )
            conn.execute(
                """
                UPDATE sync_runs
                SET finished_at=?, status='ok', conversations_ingested=?, messages_ingested=?, summary=?
                WHERE id=?
                """,
                (finished_iso, total_convs, total_msgs, summary, run_id),
            )
            prune_sync_runs(conn, keep=500)
            commit_with_retry(conn)
            enforce_db_permissions(target_db)
        else:
            summary = (
                f"Dry-run ({validated_hours:g}h): would sync {total_convs} conversations "
                f"({h_convs} Hermes, {a_convs} AGY), {total_msgs} messages; "
                f"{unchanged_skipped} unchanged skipped."
            )

        elapsed_sec = round(time.monotonic() - t0, 3)
        return {
            "status": "dry_run" if dry_run else "ok",
            "locked": False,
            "dry_run": dry_run,
            "hours": validated_hours,
            "elapsed_seconds": elapsed_sec,
            "hermes": {
                "conversations": h_convs,
                "messages": h_msgs,
                "profiles_synced": profiles_synced,
                "webchat_conversations": r_web["conversations"],
            },
            "agy": {
                "conversations": a_convs,
                "messages": a_msgs,
                "history_conversations": r_hist["conversations"],
            },
            "memory_snapshots_updated": snaps_updated,
            "total_conversations": total_convs,
            "total_messages": total_msgs,
            "unchanged_skipped": unchanged_skipped,
            "skipped_files": skipped_files,
            "skipped_lines": skipped_lines,
            "fts_mode": "incremental" if total_convs > 0 and not dry_run else "none",
            "fts_rebuilt": False,
            "analyzed": analyzed_res,
            "categorized": cat_res.get("total_categorized", 0),
            "continuity": cont_res,
            "errors": errors,
            "summary": summary,
        }
    except Exception as exc:
        err_msg = f"Incremental sync failed: {exc}"
        print(f"Error: {err_msg}", file=sys.stderr)
        if not dry_run and conn is not None and run_id is not None:
            try:
                finished_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
                conn.execute(
                    "UPDATE sync_runs SET finished_at=?, status='failed', summary=? WHERE id=?",
                    (finished_iso, err_msg[:400], run_id),
                )
                commit_with_retry(conn)
            except Exception:
                pass
        raise
    finally:
        if conn is not None:
            conn.close()
        lock_ctx.__exit__(None, None, None)


def read_systemd_timer_status(timeout: float = 1.5) -> dict:
    """Read-only inspection of chronicle-vault-sync.timer & .service via systemctl --user show."""
    base = {
        "available": False,
        "unit": "chronicle-vault-sync.timer",
        "service_unit": "chronicle-vault-sync.service",
        "active": False,
        "enabled": False,
        "active_state": "unavailable",
        "sub_state": "unknown",
        "unit_file_state": "unknown",
        "cadence": "30m",
        "next_trigger": "",
        "last_trigger": "",
        "result": "",
        "exit_status": None,
        "mem_peak_mb": None,
    }
    try:
        proc = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                "chronicle-vault-sync.timer",
                "chronicle-vault-sync.service",
                "-p",
                "Id,ActiveState,SubState,UnitFileState,NextElapseUSecRealtime,LastTriggerUSec,Result,ExecMainStatus,ExecMainStartTimestamp,ExecMainExitTimestamp,MemoryPeak",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return base

        blocks = [b.strip() for b in proc.stdout.strip().split("\n\n") if b.strip()]
        parsed = {}
        for block in blocks:
            kv = {}
            for line in block.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip()
            if kv.get("Id"):
                parsed[kv["Id"]] = kv

        timer = parsed.get("chronicle-vault-sync.timer", {})
        svc = parsed.get("chronicle-vault-sync.service", {})
        if not timer and not svc:
            return base

        mem_peak_raw = svc.get("MemoryPeak", "")
        mem_peak_mb = None
        if mem_peak_raw.isdigit():
            val = int(mem_peak_raw)
            if val < (1 << 60):
                mem_peak_mb = round(val / (1024 * 1024), 1)

        exit_raw = svc.get("ExecMainStatus", "")
        exit_status = int(exit_raw) if exit_raw.isdigit() else None

        active_state = timer.get("ActiveState", "unknown")
        unit_file_state = timer.get("UnitFileState", "unknown")
        next_trigger = timer.get("NextElapseUSecRealtime", "")
        if not next_trigger:
            try:
                lt = subprocess.run(
                    ["systemctl", "--user", "list-timers", "chronicle-vault-sync.timer", "--output=json", "--no-pager"],
                    capture_output=True,
                    text=True,
                    timeout=min(timeout, 1.0),
                )
                if lt.returncode == 0 and lt.stdout.strip():
                    arr = json.loads(lt.stdout)
                    if isinstance(arr, list) and arr and arr[0].get("next"):
                        next_us = int(arr[0]["next"])
                        if next_us > 0:
                            next_trigger = datetime.fromtimestamp(next_us / 1_000_000.0, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
            except Exception:
                pass
        return {
            "available": True,
            "unit": "chronicle-vault-sync.timer",
            "service_unit": "chronicle-vault-sync.service",
            "active": active_state == "active",
            "enabled": unit_file_state == "enabled",
            "active_state": active_state,
            "sub_state": timer.get("SubState", "unknown"),
            "unit_file_state": unit_file_state,
            "service_active_state": svc.get("ActiveState", "unknown"),
            "cadence": "30m",
            "next_trigger": next_trigger,
            "last_trigger": timer.get("LastTriggerUSec", ""),
            "last_start": svc.get("ExecMainStartTimestamp", ""),
            "last_exit": svc.get("ExecMainExitTimestamp", ""),
            "result": svc.get("Result", ""),
            "exit_status": exit_status,
            "mem_peak_mb": mem_peak_mb,
        }
    except Exception:
        return base


def get_sync_status(db_path: Optional[Union[str, Path]] = None) -> dict:
    target = resolve_db_path(db_path)
    db_info = {
        "name": target.name,
        "exists": target.exists(),
        "mode": None,
        "dir_mode": None,
        "size_mb": 0.0,
    }
    totals = {"conversations": 0, "messages": 0, "watermarks": 0, "sync_runs": 0}
    last_sync = None

    if target.parent.exists():
        try:
            db_info["dir_mode"] = oct(stat.S_IMODE(target.parent.stat().st_mode))
        except OSError:
            pass

    if target.exists():
        try:
            st = target.stat()
            db_info["mode"] = oct(stat.S_IMODE(st.st_mode))
            db_info["size_mb"] = round(st.st_size / (1024 * 1024), 2)
        except OSError:
            pass
        conn = None
        try:
            conn = get_conn(readonly=True, db_path=target)
            totals["conversations"] = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            totals["messages"] = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            try:
                totals["watermarks"] = conn.execute("SELECT COUNT(*) FROM sync_watermarks").fetchone()[0]
            except sqlite3.OperationalError:
                totals["watermarks"] = 0
            totals["sync_runs"] = conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0]
            row = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
            last_sync = dict(row) if row is not None else None
        except Exception as exc:
            db_info["error"] = str(exc)
        finally:
            if conn is not None:
                conn.close()

    return {
        "db": db_info,
        "totals": totals,
        "last_sync": last_sync,
        "timer": read_systemd_timer_status(),
    }


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(
        description="Chronicle Vault — Watermarked incremental sync for Hermes + AGY threads."
    )
    ap.add_argument(
        "--hours",
        type=float,
        default=24.0,
        help="Only inspect conversations modified within the last N hours (default: 24).",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan sources & watermarks and report what would sync with zero DB writes.",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="Emit strict JSON output (always JSON for sync-recent; switches --status to JSON).",
    )
    ap.add_argument(
        "--status",
        action="store_true",
        help="Report DB permissions, watermarks, latest sync_runs row, and systemd timer state.",
    )
    ap.add_argument(
        "--db",
        type=str,
        default=None,
        help="Override SQLite DB path (also honors CHRONICLE_VAULT_DB env var).",
    )
    ap.add_argument(
        "--lock-file",
        type=str,
        default=None,
        help="Override cross-process fcntl.flock lockfile path.",
    )
    ap.add_argument(
        "--redact-backfill",
        action="store_true",
        help="Idempotently scrub any existing unredacted secret rows & refresh their FTS5 entries.",
    )
    args = ap.parse_args(argv)

    try:
        validate_hours(args.hours)
    except ValueError as exc:
        ap.error(str(exc))

    if args.status:
        st = get_sync_status(db_path=args.db)
        if args.json:
            print(json.dumps(st, indent=2, allow_nan=False))
        else:
            t = st["timer"]
            dbi = st["db"]
            ls = st["last_sync"] or {}
            print(
                f"Chronicle Vault Sync Status | DB: {dbi['name']} ({dbi['mode']}, {dbi['size_mb']} MB) "
                f"| {st['totals']['conversations']} convs, {st['totals']['messages']} msgs, {st['totals']['watermarks']} watermarks"
            )
            print(
                f"  Timer: {t['unit']} -> {t['active_state']} ({t['unit_file_state']}) | Next: {t.get('next_trigger') or 'n/a'} | Peak Mem: {t.get('mem_peak_mb') or 'n/a'} MB"
            )
            print(
                f"  Last Sync: #{ls.get('id', '-')} [{ls.get('status', 'none')}] {ls.get('finished_at') or ls.get('started_at') or 'never'} — {ls.get('summary') or ''}"
            )
        return

    if args.redact_backfill:
        with acquire_sync_lock(args.lock_file, timeout=30.0):
            conn = init_db(db_path=args.db)
            try:
                res = redact_existing_secrets(conn)
                enforce_db_permissions(resolve_db_path(args.db))
            finally:
                conn.close()
        print(json.dumps(res, indent=2, allow_nan=False))
        return

    result = sync_recent(
        hours=args.hours,
        dry_run=args.dry_run,
        db_path=args.db,
        lock_file=args.lock_file,
    )
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()

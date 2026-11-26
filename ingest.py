#!/usr/bin/env python3
"""
Chronicle Vault — Read-Only Consolidation & Ingestion Pipeline.
Safely reads Hermes Agent history (main + all profiles + webchat + memory files)
and AGY history (transcripts + conversation_summaries.db + history.jsonl)
into the contained SQLite database without modifying any source files.

All secrets matching db.SECRET_PATTERNS are redacted at ingest time before storage
or FTS5 indexing (while preserving `has_secrets = 1` telemetry flags).
"""

import glob
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from db import (
    acquire_sync_lock,
    commit_with_retry,
    delete_fts_for_conversation,
    has_secrets,
    init_db,
    insert_fts_for_conversation,
    prune_sync_runs,
    rebuild_fts,
    redact_secrets,
)

HOME = Path.home()
HERMES_DIR = HOME / ".hermes"
AGY_DIR = HOME / ".gemini" / "antigravity-cli"

MAX_TOOL_CONTENT_CHARS = 4000
MAX_MSG_CONTENT_CHARS = 32000
MAX_TRANSCRIPT_BYTES = 32 * 1024 * 1024  # 32 MiB per transcript file
MAX_LINE_BYTES = 2 * 1024 * 1024         # 2 MiB per JSONL line

UPSERT_CONVERSATION_SQL = """
INSERT INTO conversations (
    id, raw_id, source_id, family, profile, channel, title, preview,
    model, workspace, project, parent_id, started_at, ended_at, started_iso,
    hour_of_day, user_turns, assistant_turns, tool_turns, total_messages,
    input_tokens, output_tokens, has_secrets
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(id) DO UPDATE SET
    raw_id=excluded.raw_id,
    source_id=excluded.source_id,
    family=excluded.family,
    profile=excluded.profile,
    channel=excluded.channel,
    title=excluded.title,
    preview=excluded.preview,
    model=excluded.model,
    workspace=excluded.workspace,
    project=excluded.project,
    parent_id=excluded.parent_id,
    started_at=excluded.started_at,
    ended_at=excluded.ended_at,
    started_iso=excluded.started_iso,
    hour_of_day=excluded.hour_of_day,
    user_turns=excluded.user_turns,
    assistant_turns=excluded.assistant_turns,
    tool_turns=excluded.tool_turns,
    total_messages=excluded.total_messages,
    input_tokens=excluded.input_tokens,
    output_tokens=excluded.output_tokens,
    has_secrets=excluded.has_secrets
"""

INSERT_MESSAGE_SQL = """
INSERT INTO messages (
    conversation_id, seq, role, content, tool_name, tool_calls_summary,
    model, timestamp, timestamp_iso, is_error, char_len, has_secrets, flags_json
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def ts_to_iso(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    except Exception:
        return ""


def ts_to_hour(ts: float) -> int:
    if not ts or ts <= 0:
        return -1
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().hour
    except Exception:
        return -1


def parse_iso_ts(val: str) -> float:
    if not val:
        return 0.0
    try:
        s = str(val).strip()
        if s.startswith("0001-01-01"):
            return 0.0
        s = s.replace("Z", "+00:00")
        m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", s)
        if m:
            base, frac, tz = m.groups()
            if frac:
                frac = frac[:6].ljust(6, "0")
                s = f"{base}.{frac}{tz}"
            else:
                s = f"{base}{tz}"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def extract_project_name(workspace: str, text_hint: str = "") -> str:
    if workspace:
        w = workspace.replace("file://", "").strip()
        if w.startswith("["):
            try:
                arr = json.loads(w)
                if arr:
                    w = str(arr[0]).replace("file://", "")
            except Exception:
                pass
        w = w.rstrip("/")
        if "/NullAITech/" in w:
            parts = w.split("/NullAITech/")[1].split("/")
            if parts and parts[0]:
                return parts[0]
        base = os.path.basename(w)
        if base and base not in ("zoth", "home", ""):
            return base
    if text_hint:
        m = re.search(r"NullAITech/([A-Za-z0-9_\-\.]+)", text_hint)
        if m:
            return m.group(1)
        m2 = re.search(r"\b(zoth-[a-z0-9\-]+|hermes-[a-z0-9\-]+|hexstrike|nullai-[a-z0-9\-]+|bolt\.diy)\b", text_hint, re.I)
        if m2:
            return m2.group(1).lower()
    return "general"


def summarize_tool_calls(raw) -> str:
    if not raw:
        return ""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return raw[:200]
    if isinstance(raw, list):
        names = []
        for item in raw:
            if isinstance(item, dict):
                fn = item.get("function", {})
                if isinstance(fn, dict) and fn.get("name"):
                    names.append(str(fn["name"]))
                elif item.get("name"):
                    names.append(str(item["name"]))
        return ", ".join(names[:8])
    return str(raw)[:200]


def clip_content(text: Optional[str], role: str) -> str:
    if not text:
        return ""
    s = str(text)
    limit = MAX_TOOL_CONTENT_CHARS if role == "tool" else MAX_MSG_CONTENT_CHARS
    if len(s) > limit:
        return s[:limit] + f"\n… [truncated {len(s) - limit:,} chars]"
    return s


def redact_and_flag(text: str) -> Tuple[str, int]:
    """Detect and redact secrets at ingest time before storing in DB or FTS5."""
    if not text:
        return "", 0
    if has_secrets(text):
        return redact_secrets(text), 1
    return text, 0


def is_safe_source_file(
    path: Path,
    base_dir: Path,
    max_bytes: Optional[int] = MAX_TRANSCRIPT_BYTES,
) -> Tuple[bool, Optional[str]]:
    """
    Validate that `path` is a regular non-symlink file contained strictly inside `base_dir`
    (with no symlinked intermediate components below `base_dir`) and within `max_bytes`.
    """
    try:
        base_resolved = base_dir.resolve()
    except OSError as exc:
        return False, f"base_resolve_error:{exc}"

    if path.is_symlink():
        return False, "symlink_rejected"

    # Check intermediate directories inside base_dir for symlinks
    try:
        rel_parts = path.relative_to(base_dir).parts
        cur = base_dir
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink():
                return False, "symlink_rejected"
    except ValueError:
        pass

    try:
        resolved = path.resolve()
    except OSError as exc:
        return False, f"resolve_error:{exc}"

    try:
        if not resolved.is_relative_to(base_resolved):
            return False, "path_outside_base"
    except AttributeError:
        if not str(resolved).startswith(str(base_resolved) + os.sep) and resolved != base_resolved:
            return False, "path_outside_base"

    if not resolved.is_file():
        return False, "not_regular_file"

    if max_bytes is not None:
        try:
            st = resolved.stat()
            if st.st_size > max_bytes:
                return False, f"file_too_large:{st.st_size}>{max_bytes}"
        except OSError as exc:
            return False, f"stat_error:{exc}"

    return True, None


def build_hermes_messages(
    conv_id: str,
    rows,
    model: str,
    started_at: float,
    ended_at: float,
) -> Tuple[list, float, float, int, int, int, str, int]:
    """Shared Hermes message row normalizer with ingest-time secret redaction."""
    first_user_preview = ""
    user_turns = 0
    assistant_turns = 0
    tool_turns = 0
    conv_has_secrets = 0
    msg_batch = []

    for seq, m in enumerate(rows):
        md = dict(m)
        role = str(md.get("role") or "assistant").lower()
        if role not in ("user", "assistant", "tool", "system"):
            role = "assistant"
        raw_content = md.get("content") or ""
        if isinstance(raw_content, (dict, list)):
            raw_content = json.dumps(raw_content)
        clipped = clip_content(raw_content, role)
        content, sec = redact_and_flag(clipped)
        if sec:
            conv_has_secrets = 1

        tool_name = str(md.get("tool_name") or "")
        tc_summary = summarize_tool_calls(md.get("tool_calls"))
        ts = float(md.get("timestamp") or started_at or 0)
        if not started_at and ts:
            started_at = ts
        if ts > ended_at:
            ended_at = ts

        is_err = 0
        if role == "tool" and content:
            low = content[:500].lower()
            if any(
                k in low
                for k in (
                    "traceback",
                    "error:",
                    "command exited with code 1",
                    "command exited with code 2",
                    "failed",
                    "permission denied",
                    "no such file",
                )
            ):
                is_err = 1

        if role == "user":
            user_turns += 1
            if not first_user_preview and content.strip():
                first_user_preview = content.strip().replace("\n", " ")[:220]
        elif role == "assistant":
            assistant_turns += 1
        elif role == "tool":
            tool_turns += 1

        msg_batch.append(
            (
                conv_id,
                seq,
                role,
                content,
                tool_name,
                tc_summary,
                model if role == "assistant" else "",
                ts,
                ts_to_iso(ts),
                is_err,
                len(content),
                sec,
                "[]",
            )
        )

    return (
        msg_batch,
        started_at,
        ended_at,
        user_turns,
        assistant_turns,
        tool_turns,
        first_user_preview,
        conv_has_secrets,
    )


def parse_agy_transcript_file(
    fpath: Path,
    conv_id: str,
    max_line_bytes: int = MAX_LINE_BYTES,
) -> Tuple[list, dict, dict]:
    """
    Shared AGY transcript.jsonl parser with:
    - Non-dict JSON guard (`null`, `[]`, primitives skipped without dropping file)
    - Malformed JSON line skipping with structured counters
    - Per-line byte cap
    - Ingest-time secret redaction
    """
    msg_batch = []
    started = 0.0
    ended = 0.0
    u_turns = a_turns = t_turns = 0
    in_tok = out_tok = 0
    last_model = ""
    first_user_preview = ""
    conv_sec = 0
    seq = 0
    skipped_lines = 0

    with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            if len(raw_line.encode("utf-8", errors="ignore")) > max_line_bytes:
                skipped_lines += 1
                continue
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                skipped_lines += 1
                continue

            if not isinstance(obj, dict):
                skipped_lines += 1
                continue

            stype = str(obj.get("type") or "")
            status = str(obj.get("status") or "")
            ts = parse_iso_ts(obj.get("created_at") or "")
            if ts:
                if not started or ts < started:
                    started = ts
                if ts > ended:
                    ended = ts

            if obj.get("model"):
                last_model = str(obj["model"])
            try:
                in_tok += int(obj.get("input_tokens") or 0)
                out_tok += int(obj.get("output_tokens") or 0)
            except Exception:
                pass

            content = obj.get("content") or ""
            if isinstance(content, (dict, list)):
                content = json.dumps(content)
            err_text = obj.get("error") or ""
            if isinstance(err_text, (dict, list)):
                err_text = json.dumps(err_text)
            tc_summary = summarize_tool_calls(obj.get("tool_calls"))

            if stype == "USER_INPUT":
                role = "user"
                u_turns += 1
            elif stype == "PLANNER_RESPONSE":
                role = "assistant"
                a_turns += 1
                if not content and tc_summary:
                    content = f"[Tool calls: {tc_summary}]"
            elif stype == "SYSTEM_MESSAGE":
                if "Reminder: work efficiently" in str(content):
                    continue
                role = "system"
            else:
                role = "tool"
                t_turns += 1

            if err_text:
                content = f"{content}\n[ERROR] {err_text}".strip()

            clipped = clip_content(content, role)
            if not clipped and not tc_summary:
                continue

            safe_content, sec = redact_and_flag(clipped)
            if sec:
                conv_sec = 1

            if role == "user" and not first_user_preview and safe_content.strip():
                first_user_preview = safe_content.strip().replace("\n", " ")[:220]

            is_err = 1 if (status == "ERROR" or err_text) else 0
            if not is_err and role == "tool" and safe_content:
                low = safe_content[:400].lower()
                if any(
                    k in low
                    for k in (
                        "command exited with code 1",
                        "command exited with code 2",
                        "traceback",
                        "error:",
                    )
                ):
                    is_err = 1

            msg_batch.append(
                (
                    conv_id,
                    seq,
                    role,
                    safe_content,
                    tc_summary.split(",")[0].strip() if tc_summary else "",
                    tc_summary,
                    str(obj.get("model") or "") if role == "assistant" else "",
                    ts,
                    ts_to_iso(ts),
                    is_err,
                    len(safe_content),
                    sec,
                    "[]",
                )
            )
            seq += 1

    meta = {
        "started": started,
        "ended": ended,
        "u_turns": u_turns,
        "a_turns": a_turns,
        "t_turns": t_turns,
        "in_tok": in_tok,
        "out_tok": out_tok,
        "last_model": last_model,
        "first_user_preview": first_user_preview,
        "conv_sec": conv_sec,
    }
    stats = {"skipped_lines": skipped_lines}
    return msg_batch, meta, stats


def upsert_conversation_and_messages(
    conn: sqlite3.Connection,
    conv_tuple: tuple,
    msg_batch: list,
    incremental_fts: bool = False,
) -> None:
    """
    Replace a conversation's messages and upsert conversation metadata while preserving
    existing friction/taxonomy fields. Optionally updates messages_fts incrementally.
    """
    conv_id = conv_tuple[0]
    if incremental_fts:
        delete_fts_for_conversation(conn, conv_id)
    conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conv_id,))
    conn.execute(UPSERT_CONVERSATION_SQL, conv_tuple)
    if msg_batch:
        conn.executemany(INSERT_MESSAGE_SQL, msg_batch)
        if incremental_fts:
            insert_fts_for_conversation(conn, conv_id)


def ingest_hermes_db(
    conn: sqlite3.Connection,
    db_path: Path,
    profile_label: str,
    incremental_fts: bool = False,
) -> Tuple[int, int]:
    source_id = f"hermes:{profile_label}"
    if not db_path.exists():
        return 0, 0

    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
    src.row_factory = sqlite3.Row
    try:
        scur = src.cursor()
        scur.execute("SELECT * FROM sessions ORDER BY started_at DESC")
        sessions = scur.fetchall()

        conv_count = 0
        msg_count = 0

        for s in sessions:
            sdict = dict(s)
            raw_id = str(sdict.get("id", ""))
            if not raw_id:
                continue
            conv_id = f"hermes:{profile_label}:{raw_id}"
            channel = str(sdict.get("source") or "cli")
            title = str(sdict.get("title") or "").strip()
            model = str(sdict.get("model") or "")
            cwd = str(sdict.get("cwd") or "")
            parent_id = str(sdict.get("parent_session_id") or "")
            started_at = float(sdict.get("started_at") or 0)
            ended_at = float(sdict.get("ended_at") or started_at or 0)
            in_tok = int(sdict.get("input_tokens") or 0)
            out_tok = int(sdict.get("output_tokens") or 0)

            scur.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC",
                (raw_id,),
            )
            rows = scur.fetchall()
            if not rows:
                continue

            (
                msg_batch,
                started_at,
                ended_at,
                user_turns,
                assistant_turns,
                tool_turns,
                first_user_preview,
                conv_has_secrets,
            ) = build_hermes_messages(conv_id, rows, model, started_at, ended_at)

            if not title:
                title = first_user_preview[:90] if first_user_preview else f"Hermes {channel} ({raw_id[:16]})"
            title, title_sec = redact_and_flag(title)
            first_user_preview, prev_sec = redact_and_flag(first_user_preview)
            if title_sec or prev_sec:
                conv_has_secrets = 1

            project = extract_project_name(cwd, f"{title} {first_user_preview}")
            conv_tuple = (
                conv_id, raw_id, source_id, "hermes", profile_label, channel,
                title, first_user_preview, model, cwd, project, parent_id,
                started_at, ended_at, ts_to_iso(started_at), ts_to_hour(started_at),
                user_turns, assistant_turns, tool_turns, len(msg_batch),
                in_tok, out_tok, conv_has_secrets,
            )
            upsert_conversation_and_messages(conn, conv_tuple, msg_batch, incremental_fts=incremental_fts)
            conv_count += 1
            msg_count += len(msg_batch)
    finally:
        src.close()

    conn.execute(
        """
        INSERT OR REPLACE INTO sources (id, family, subtype, label, path, conversations_count, messages_count, last_synced_at, status)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            source_id, "hermes", "main" if profile_label == "main" else "profile",
            f"Hermes ({profile_label})", str(db_path), conv_count, msg_count,
            datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"), "ok"
        ),
    )
    commit_with_retry(conn)
    return conv_count, msg_count


def ingest_hermes_webchat(
    conn: sqlite3.Connection,
    hermes_dir: Optional[Path] = None,
    incremental_fts: bool = False,
) -> Tuple[int, int]:
    base = hermes_dir if hermes_dir is not None else HERMES_DIR
    path = base / "webchat" / "history.jsonl"
    source_id = "hermes:webchat"
    if not path.exists():
        return 0, 0
    ok, reason = is_safe_source_file(path, base, max_bytes=MAX_TRANSCRIPT_BYTES)
    if not ok:
        print(f"Warning: skipping webchat {path.name}: {reason}", file=sys.stderr)
        return 0, 0

    sessions: Dict[str, List[dict]] = {}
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

    conv_count = 0
    msg_count = 0
    for sid, items in sessions.items():
        conv_id = f"hermes:webchat:{sid}"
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
            raw_txt = it.get("content") or it.get("message") or it.get("text") or ""
            clipped = clip_content(raw_txt, role)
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
            msg_batch.append((
                conv_id, seq, role, content, "", "", str(it.get("model") or ""),
                ts, ts_to_iso(ts), 0, len(content), sec, "[]"
            ))

        if not msg_batch:
            continue
        title = preview[:90] if preview else f"Hermes Webchat ({sid[:16]})"
        title, t_sec = redact_and_flag(title)
        preview, p_sec = redact_and_flag(preview)
        if t_sec or p_sec:
            conv_sec = 1
        conv_tuple = (
            conv_id, sid, source_id, "hermes", "webchat", "webchat",
            title, preview, "", "", extract_project_name("", preview), "",
            started, ended, ts_to_iso(started), ts_to_hour(started),
            u_turns, a_turns, 0, len(msg_batch), 0, 0, conv_sec,
        )
        upsert_conversation_and_messages(conn, conv_tuple, msg_batch, incremental_fts=incremental_fts)
        conv_count += 1
        msg_count += len(msg_batch)

    conn.execute(
        """
        INSERT OR REPLACE INTO sources (id, family, subtype, label, path, conversations_count, messages_count, last_synced_at, status)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            source_id, "hermes", "webchat", "Hermes Webchat", str(path),
            conv_count, msg_count, datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"), "ok"
        ),
    )
    commit_with_retry(conn)
    return conv_count, msg_count


def load_agy_summaries(agy_dir: Optional[Path] = None) -> Dict[str, dict]:
    base = agy_dir if agy_dir is not None else AGY_DIR
    db_path = base / "conversation_summaries.db"
    meta: Dict[str, dict] = {}
    if not db_path.exists():
        return meta
    src = None
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
        src.row_factory = sqlite3.Row
        cur = src.cursor()
        cur.execute(
            "SELECT conversation_id, title, preview, workspace_uris, parent_conversation_id, nesting_depth, last_modified_time FROM conversation_summaries"
        )
        for r in cur.fetchall():
            meta[str(r["conversation_id"])] = dict(r)
    except Exception as e:
        print(f"Warning: could not read AGY summaries: {e}", file=sys.stderr)
    finally:
        if src is not None:
            src.close()
    return meta


def ingest_agy_transcripts(
    conn: sqlite3.Connection,
    agy_dir: Optional[Path] = None,
    incremental_fts: bool = False,
) -> Tuple[int, int]:
    base = agy_dir if agy_dir is not None else AGY_DIR
    source_id = "agy:transcripts"
    summaries = load_agy_summaries(base)
    files = sorted(glob.glob(str(base / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")))

    conv_count = 0
    msg_count = 0

    for fpath in files:
        p = Path(fpath)
        ok, reason = is_safe_source_file(p, base, max_bytes=MAX_TRANSCRIPT_BYTES)
        if not ok:
            print(f"Warning: skipping AGY transcript {p.name}: {reason}", file=sys.stderr)
            continue
        raw_id = p.parent.parent.parent.name
        conv_id = f"agy:{raw_id}"
        smeta = summaries.get(raw_id, {})

        try:
            msg_batch, meta, _stats = parse_agy_transcript_file(p, conv_id)
        except Exception as e:
            print(f"Warning reading {p}: {e}", file=sys.stderr)
            continue

        if not msg_batch:
            continue

        title = str(smeta.get("title") or "").strip()
        if not title:
            title = meta["first_user_preview"][:90] if meta["first_user_preview"] else f"AGY Session ({raw_id[:12]})"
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
            conv_id, raw_id, source_id, "agy", "agy-cli", channel,
            title, preview, meta["last_model"], workspace, project, parent_id,
            meta["started"], meta["ended"], ts_to_iso(meta["started"]), ts_to_hour(meta["started"]),
            meta["u_turns"], meta["a_turns"], meta["t_turns"], len(msg_batch),
            meta["in_tok"], meta["out_tok"], conv_sec,
        )
        upsert_conversation_and_messages(conn, conv_tuple, msg_batch, incremental_fts=incremental_fts)
        conv_count += 1
        msg_count += len(msg_batch)

    conn.execute(
        """
        INSERT OR REPLACE INTO sources (id, family, subtype, label, path, conversations_count, messages_count, last_synced_at, status)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            source_id, "agy", "transcript", "AGY Transcripts", str(base / "brain"),
            conv_count, msg_count, datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"), "ok"
        ),
    )
    commit_with_retry(conn)
    return conv_count, msg_count


def ingest_agy_history_prompts(
    conn: sqlite3.Connection,
    agy_dir: Optional[Path] = None,
    incremental_fts: bool = False,
) -> Tuple[int, int]:
    """Ingest prompts from AGY history.jsonl for conversations that don't have a brain transcript."""
    base = agy_dir if agy_dir is not None else AGY_DIR
    path = base / "history.jsonl"
    source_id = "agy:history"
    if not path.exists():
        return 0, 0
    ok, reason = is_safe_source_file(path, base, max_bytes=MAX_TRANSCRIPT_BYTES)
    if not ok:
        print(f"Warning: skipping AGY history {path.name}: {reason}", file=sys.stderr)
        return 0, 0

    existing_raw = {
        r[0] for r in conn.execute("SELECT raw_id FROM conversations WHERE family='agy' AND source_id='agy:transcripts'").fetchall()
    }
    summaries = load_agy_summaries(base)
    grouped: Dict[str, List[dict]] = {}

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
            key = cid if cid else f"prompts-{datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d') if ts else 'undated'}"
            grouped.setdefault(key, []).append({"text": text, "ts": ts, "workspace": str(obj.get("workspace") or "")})

    conv_count = 0
    msg_count = 0
    for key, items in grouped.items():
        conv_id = f"agy:hist:{key}"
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
            msg_batch.append((
                conv_id, seq, "user", txt, "", "", "",
                it["ts"], ts_to_iso(it["ts"]), 0, len(txt), sec, "[]"
            ))

        preview_raw = msg_batch[0][3].replace("\n", " ")[:220] if msg_batch else ""
        title_raw = str(smeta.get("title") or "").strip() or preview_raw[:90]
        title, t_sec = redact_and_flag(title_raw)
        preview, p_sec = redact_and_flag(preview_raw)
        if t_sec or p_sec:
            conv_sec = 1

        conv_tuple = (
            conv_id, key, source_id, "agy", "agy-cli", "history",
            title, preview, "", workspace, extract_project_name(workspace, title), "",
            started, ended, ts_to_iso(started), ts_to_hour(started),
            len(msg_batch), 0, 0, len(msg_batch), 0, 0, conv_sec,
        )
        upsert_conversation_and_messages(conn, conv_tuple, msg_batch, incremental_fts=incremental_fts)
        conv_count += 1
        msg_count += len(msg_batch)

    conn.execute(
        """
        INSERT OR REPLACE INTO sources (id, family, subtype, label, path, conversations_count, messages_count, last_synced_at, status)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            source_id, "agy", "history", "AGY Prompt History", str(path),
            conv_count, msg_count, datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"), "ok"
        ),
    )
    commit_with_retry(conn)
    return conv_count, msg_count


def ingest_memory_snapshots(
    conn: sqlite3.Connection,
    hermes_dir: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> int:
    h_dir = hermes_dir if hermes_dir is not None else HERMES_DIR
    u_home = home_dir if home_dir is not None else HOME
    files = [
        ("hermes:USER.md", "Hermes USER.md", h_dir / "memories" / "USER.md", h_dir),
        ("hermes:MEMORY.md", "Hermes MEMORY.md", h_dir / "memories" / "MEMORY.md", h_dir),
        ("hermes:SOUL.md", "Hermes SOUL.md", h_dir / "SOUL.md", h_dir),
        ("agy:GEMINI.md", "AGY GEMINI.md", u_home / ".gemini" / "config" / "GEMINI.md", u_home / ".gemini"),
    ]
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    count = 0
    for sid, label, path, base in files:
        if path.exists():
            ok, _reason = is_safe_source_file(path, base, max_bytes=4 * 1024 * 1024)
            if not ok:
                continue
            raw = path.read_text(encoding="utf-8", errors="replace")
            safe = redact_secrets(raw) if has_secrets(raw) else raw
            conn.execute(
                "INSERT OR REPLACE INTO memory_snapshots (id, source_label, path, content, captured_at) VALUES (?,?,?,?,?)",
                (sid, label, str(path), safe, now),
            )
            count += 1
    commit_with_retry(conn)
    return count


def run_full_ingest(db_path=None, lock_file=None) -> dict:
    with acquire_sync_lock(lock_file, timeout=30.0):
        conn = init_db(db_path=db_path)
        started = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        cur = conn.execute(
            "INSERT INTO sync_runs (started_at, status) VALUES (?, ?)",
            (started, "running"),
        )
        run_id = cur.lastrowid
        commit_with_retry(conn)

        try:
            total_convs = 0
            total_msgs = 0
            breakdown = {}

            c, m = ingest_hermes_db(conn, HERMES_DIR / "state.db", "main")
            total_convs += c
            total_msgs += m
            breakdown["hermes:main"] = {"conversations": c, "messages": m}

            for pdb in sorted(glob.glob(str(HERMES_DIR / "profiles" / "*" / "state.db"))):
                p = Path(pdb)
                ok, _ = is_safe_source_file(p, HERMES_DIR, max_bytes=None)
                if not ok:
                    continue
                pname = p.parent.name
                c, m = ingest_hermes_db(conn, p, pname)
                total_convs += c
                total_msgs += m
                breakdown[f"hermes:{pname}"] = {"conversations": c, "messages": m}

            c, m = ingest_hermes_webchat(conn)
            total_convs += c
            total_msgs += m
            breakdown["hermes:webchat"] = {"conversations": c, "messages": m}

            c, m = ingest_agy_transcripts(conn)
            total_convs += c
            total_msgs += m
            breakdown["agy:transcripts"] = {"conversations": c, "messages": m}

            c, m = ingest_agy_history_prompts(conn)
            total_convs += c
            total_msgs += m
            breakdown["agy:history"] = {"conversations": c, "messages": m}

            snaps = ingest_memory_snapshots(conn)
            breakdown["memory_snapshots"] = snaps

            rebuild_fts(conn)

            finished = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            summary = f"Ingested {total_convs:,} conversations and {total_msgs:,} messages across Hermes & AGY."
            conn.execute(
                """
                UPDATE sync_runs
                SET finished_at=?, status='ok', conversations_ingested=?, messages_ingested=?, summary=?
                WHERE id=?
                """,
                (finished, total_convs, total_msgs, summary, run_id),
            )
            prune_sync_runs(conn, keep=500)
            commit_with_retry(conn)

            return {
                "run_id": run_id,
                "started_at": started,
                "finished_at": finished,
                "conversations": total_convs,
                "messages": total_msgs,
                "breakdown": breakdown,
            }
        except Exception as exc:
            finished = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            try:
                conn.execute(
                    "UPDATE sync_runs SET finished_at=?, status='failed', summary=? WHERE id=?",
                    (finished, f"Full ingest failed: {exc}"[:400], run_id),
                )
                commit_with_retry(conn)
            except Exception:
                pass
            raise
        finally:
            conn.close()


if __name__ == "__main__":
    res = run_full_ingest()
    print(json.dumps(res, indent=2, allow_nan=False))

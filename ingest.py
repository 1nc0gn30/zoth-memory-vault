#!/usr/bin/env python3
"""
Chronicle Vault — Read-Only Consolidation & Ingestion Pipeline.
Safely reads Hermes Agent history (main + all profiles + webchat + memory files)
and AGY history (transcripts + conversation_summaries.db + history.jsonl)
into the contained SQLite database without modifying any source files.
"""

import glob
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from db import init_db, rebuild_fts, has_secrets

HOME = Path.home()
HERMES_DIR = HOME / ".hermes"
AGY_DIR = HOME / ".gemini" / "antigravity-cli"

MAX_TOOL_CONTENT_CHARS = 4000
MAX_MSG_CONTENT_CHARS = 32000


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
        # Truncate nanoseconds to microseconds if present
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
        # Handle JSON array or comma list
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
    # Try detecting a known repo mention in text_hint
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


def ingest_hermes_db(conn: sqlite3.Connection, db_path: Path, profile_label: str) -> Tuple[int, int]:
    source_id = f"hermes:{profile_label}"
    if not db_path.exists():
        return 0, 0

    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
    src.row_factory = sqlite3.Row
    scur = src.cursor()

    # Check available columns on sessions
    scur.execute("PRAGMA table_info(sessions)")
    sess_cols = {r[1] for r in scur.fetchall()}
    scur.execute("PRAGMA table_info(messages)")
    msg_cols = {r[1] for r in scur.fetchall()}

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

        # Fetch messages for this session
        scur.execute(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC",
            (raw_id,),
        )
        rows = scur.fetchall()
        if not rows:
            continue

        # Delete existing messages if re-syncing
        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conv_id,))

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
            content = clip_content(raw_content, role)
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
                if any(k in low for k in ("traceback", "error:", "command exited with code 1", "command exited with code 2", "failed", "permission denied", "no such file")):
                    is_err = 1

            sec = 1 if has_secrets(content) else 0
            if sec:
                conv_has_secrets = 1

            if role == "user":
                user_turns += 1
                if not first_user_preview and content.strip():
                    first_user_preview = content.strip().replace("\n", " ")[:220]
            elif role == "assistant":
                assistant_turns += 1
            elif role == "tool":
                tool_turns += 1

            msg_batch.append((
                conv_id, seq, role, content, tool_name, tc_summary,
                model if role == "assistant" else "",
                ts, ts_to_iso(ts), is_err, len(content), sec, "[]"
            ))

        if not title:
            title = first_user_preview[:90] if first_user_preview else f"Hermes {channel} ({raw_id[:16]})"
        project = extract_project_name(cwd, f"{title} {first_user_preview}")

        conn.execute(
            """
            INSERT OR REPLACE INTO conversations (
                id, raw_id, source_id, family, profile, channel, title, preview,
                model, workspace, project, parent_id, started_at, ended_at, started_iso,
                hour_of_day, user_turns, assistant_turns, tool_turns, total_messages,
                input_tokens, output_tokens, has_secrets
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                conv_id, raw_id, source_id, "hermes", profile_label, channel,
                title, first_user_preview, model, cwd, project, parent_id,
                started_at, ended_at, ts_to_iso(started_at), ts_to_hour(started_at),
                user_turns, assistant_turns, tool_turns, len(msg_batch),
                in_tok, out_tok, conv_has_secrets
            ),
        )
        conn.executemany(
            """
            INSERT INTO messages (
                conversation_id, seq, role, content, tool_name, tool_calls_summary,
                model, timestamp, timestamp_iso, is_error, char_len, has_secrets, flags_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            msg_batch,
        )
        conv_count += 1
        msg_count += len(msg_batch)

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
    conn.commit()
    return conv_count, msg_count


def ingest_hermes_webchat(conn: sqlite3.Connection) -> Tuple[int, int]:
    path = HERMES_DIR / "webchat" / "history.jsonl"
    source_id = "hermes:webchat"
    if not path.exists():
        return 0, 0

    sessions: Dict[str, List[dict]] = {}
    with open(path, "r", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            sid = str(obj.get("session_id") or obj.get("conversation_id") or "webchat-default")
            sessions.setdefault(sid, []).append(obj)

    conv_count = 0
    msg_count = 0
    for sid, items in sessions.items():
        conv_id = f"hermes:webchat:{sid}"
        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conv_id,))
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
            content = clip_content(it.get("content") or it.get("message") or it.get("text") or "", role)
            ts = float(it.get("timestamp") or 0)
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
            sec = 1 if has_secrets(content) else 0
            if sec:
                conv_sec = 1
            msg_batch.append((
                conv_id, seq, role, content, "", "", str(it.get("model") or ""),
                ts, ts_to_iso(ts), 0, len(content), sec, "[]"
            ))

        if not msg_batch:
            continue
        title = preview[:90] if preview else f"Hermes Webchat ({sid[:16]})"
        conn.execute(
            """
            INSERT OR REPLACE INTO conversations (
                id, raw_id, source_id, family, profile, channel, title, preview,
                model, workspace, project, parent_id, started_at, ended_at, started_iso,
                hour_of_day, user_turns, assistant_turns, tool_turns, total_messages, has_secrets
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                conv_id, sid, source_id, "hermes", "webchat", "webchat",
                title, preview, "", "", extract_project_name("", preview), "",
                started, ended, ts_to_iso(started), ts_to_hour(started),
                u_turns, a_turns, 0, len(msg_batch), conv_sec
            ),
        )
        conn.executemany(
            """
            INSERT INTO messages (
                conversation_id, seq, role, content, tool_name, tool_calls_summary,
                model, timestamp, timestamp_iso, is_error, char_len, has_secrets, flags_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            msg_batch,
        )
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
    conn.commit()
    return conv_count, msg_count


def load_agy_summaries() -> Dict[str, dict]:
    db_path = AGY_DIR / "conversation_summaries.db"
    meta: Dict[str, dict] = {}
    if not db_path.exists():
        return meta
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
        src.row_factory = sqlite3.Row
        cur = src.cursor()
        cur.execute(
            "SELECT conversation_id, title, preview, workspace_uris, parent_conversation_id, nesting_depth, last_modified_time FROM conversation_summaries"
        )
        for r in cur.fetchall():
            meta[str(r["conversation_id"])] = dict(r)
        src.close()
    except Exception as e:
        print(f"Warning: could not read AGY summaries: {e}")
    return meta


def ingest_agy_transcripts(conn: sqlite3.Connection) -> Tuple[int, int]:
    source_id = "agy:transcripts"
    summaries = load_agy_summaries()
    files = sorted(glob.glob(str(AGY_DIR / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")))

    conv_count = 0
    msg_count = 0

    for fpath in files:
        p = Path(fpath)
        raw_id = p.parent.parent.parent.name
        conv_id = f"agy:{raw_id}"
        smeta = summaries.get(raw_id, {})

        msg_batch = []
        started = 0.0
        ended = 0.0
        u_turns = a_turns = t_turns = 0
        in_tok = out_tok = 0
        last_model = ""
        first_user_preview = ""
        conv_sec = 0
        seq = 0

        try:
            with open(fpath, "r", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue

                    stype = str(obj.get("type") or "")
                    source_role = str(obj.get("source") or "")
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
                    err_text = obj.get("error") or ""
                    tc_summary = summarize_tool_calls(obj.get("tool_calls"))

                    if stype == "USER_INPUT":
                        role = "user"
                        u_turns += 1
                        if not first_user_preview and content.strip():
                            first_user_preview = content.strip().replace("\n", " ")[:220]
                    elif stype == "PLANNER_RESPONSE":
                        role = "assistant"
                        a_turns += 1
                        if not content and tc_summary:
                            content = f"[Tool calls: {tc_summary}]"
                    elif stype == "SYSTEM_MESSAGE":
                        # Skip noisy internal reminders unless substantive
                        if "Reminder: work efficiently" in content:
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

                    is_err = 1 if (status == "ERROR" or err_text) else 0
                    if not is_err and role == "tool" and clipped:
                        low = clipped[:400].lower()
                        if any(k in low for k in ("command exited with code 1", "command exited with code 2", "traceback", "error:")):
                            is_err = 1

                    sec = 1 if has_secrets(clipped) else 0
                    if sec:
                        conv_sec = 1

                    msg_batch.append((
                        conv_id, seq, role, clipped,
                        tc_summary.split(",")[0].strip() if tc_summary else "",
                        tc_summary,
                        str(obj.get("model") or "") if role == "assistant" else "",
                        ts, ts_to_iso(ts), is_err, len(clipped), sec, "[]"
                    ))
                    seq += 1
        except Exception as e:
            print(f"Warning reading {fpath}: {e}")
            continue

        if not msg_batch:
            continue

        title = str(smeta.get("title") or "").strip()
        if not title:
            title = first_user_preview[:90] if first_user_preview else f"AGY Session ({raw_id[:12]})"
        preview = str(smeta.get("preview") or first_user_preview or "").strip()[:240]
        workspace = str(smeta.get("workspace_uris") or "")
        parent_id = str(smeta.get("parent_conversation_id") or "")
        depth = int(smeta.get("nesting_depth") or 0)
        channel = "subagent" if depth > 0 or parent_id else "transcript"
        project = extract_project_name(workspace, f"{title} {preview}")

        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conv_id,))
        conn.execute(
            """
            INSERT OR REPLACE INTO conversations (
                id, raw_id, source_id, family, profile, channel, title, preview,
                model, workspace, project, parent_id, started_at, ended_at, started_iso,
                hour_of_day, user_turns, assistant_turns, tool_turns, total_messages,
                input_tokens, output_tokens, has_secrets
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                conv_id, raw_id, source_id, "agy", "agy-cli", channel,
                title, preview, last_model, workspace, project, parent_id,
                started, ended, ts_to_iso(started), ts_to_hour(started),
                u_turns, a_turns, t_turns, len(msg_batch),
                in_tok, out_tok, conv_sec
            ),
        )
        conn.executemany(
            """
            INSERT INTO messages (
                conversation_id, seq, role, content, tool_name, tool_calls_summary,
                model, timestamp, timestamp_iso, is_error, char_len, has_secrets, flags_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            msg_batch,
        )
        conv_count += 1
        msg_count += len(msg_batch)

    conn.execute(
        """
        INSERT OR REPLACE INTO sources (id, family, subtype, label, path, conversations_count, messages_count, last_synced_at, status)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            source_id, "agy", "transcript", "AGY Transcripts", str(AGY_DIR / "brain"),
            conv_count, msg_count, datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"), "ok"
        ),
    )
    conn.commit()
    return conv_count, msg_count


def ingest_agy_history_prompts(conn: sqlite3.Connection) -> Tuple[int, int]:
    """Ingest prompts from AGY history.jsonl for conversations that don't have a brain transcript."""
    path = AGY_DIR / "history.jsonl"
    source_id = "agy:history"
    if not path.exists():
        return 0, 0

    existing_raw = {
        r[0] for r in conn.execute("SELECT raw_id FROM conversations WHERE family='agy' AND source_id='agy:transcripts'").fetchall()
    }
    summaries = load_agy_summaries()
    grouped: Dict[str, List[dict]] = {}

    with open(path, "r", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") == "slash_command":
                continue
            text = str(obj.get("display") or "").strip()
            if not text or text.startswith("/"):
                continue
            cid = str(obj.get("conversationId") or "").strip()
            if cid and cid in existing_raw:
                continue
            ts = float(obj.get("timestamp") or 0)
            if ts > 1e12:
                ts = ts / 1000.0
            key = cid if cid else f"prompts-{datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d') if ts else 'undated'}"
            grouped.setdefault(key, []).append({"text": text, "ts": ts, "workspace": str(obj.get("workspace") or "")})

    conv_count = 0
    msg_count = 0
    for key, items in grouped.items():
        conv_id = f"agy:hist:{key}"
        smeta = summaries.get(key, {})
        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conv_id,))
        msg_batch = []
        started = min((i["ts"] for i in items if i["ts"]), default=0.0)
        ended = max((i["ts"] for i in items if i["ts"]), default=started)
        workspace = items[0].get("workspace") or str(smeta.get("workspace_uris") or "")
        preview = items[0]["text"].replace("\n", " ")[:220]
        title = str(smeta.get("title") or "").strip() or preview[:90]
        conv_sec = 0

        for seq, it in enumerate(items):
            txt = clip_content(it["text"], "user")
            sec = 1 if has_secrets(txt) else 0
            if sec:
                conv_sec = 1
            msg_batch.append((
                conv_id, seq, "user", txt, "", "", "",
                it["ts"], ts_to_iso(it["ts"]), 0, len(txt), sec, "[]"
            ))

        conn.execute(
            """
            INSERT OR REPLACE INTO conversations (
                id, raw_id, source_id, family, profile, channel, title, preview,
                model, workspace, project, parent_id, started_at, ended_at, started_iso,
                hour_of_day, user_turns, assistant_turns, tool_turns, total_messages, has_secrets
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                conv_id, key, source_id, "agy", "agy-cli", "history",
                title, preview, "", workspace, extract_project_name(workspace, title), "",
                started, ended, ts_to_iso(started), ts_to_hour(started),
                len(msg_batch), 0, 0, len(msg_batch), conv_sec
            ),
        )
        conn.executemany(
            """
            INSERT INTO messages (
                conversation_id, seq, role, content, tool_name, tool_calls_summary,
                model, timestamp, timestamp_iso, is_error, char_len, has_secrets, flags_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            msg_batch,
        )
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
    conn.commit()
    return conv_count, msg_count


def ingest_memory_snapshots(conn: sqlite3.Connection) -> int:
    files = [
        ("hermes:USER.md", "Hermes USER.md", HERMES_DIR / "memories" / "USER.md"),
        ("hermes:MEMORY.md", "Hermes MEMORY.md", HERMES_DIR / "memories" / "MEMORY.md"),
        ("hermes:SOUL.md", "Hermes SOUL.md", HERMES_DIR / "SOUL.md"),
        ("agy:GEMINI.md", "AGY GEMINI.md", HOME / ".gemini" / "config" / "GEMINI.md"),
    ]
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    count = 0
    for sid, label, path in files:
        if path.exists():
            content = path.read_text(errors="replace")
            conn.execute(
                "INSERT OR REPLACE INTO memory_snapshots (id, source_label, path, content, captured_at) VALUES (?,?,?,?,?)",
                (sid, label, str(path), content, now),
            )
            count += 1
    conn.commit()
    return count


def run_full_ingest() -> dict:
    conn = init_db()
    started = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO sync_runs (started_at, status) VALUES (?, ?)",
        (started, "running"),
    )
    run_id = cur.lastrowid
    conn.commit()

    total_convs = 0
    total_msgs = 0
    breakdown = {}

    # 1. Hermes main
    c, m = ingest_hermes_db(conn, HERMES_DIR / "state.db", "main")
    total_convs += c
    total_msgs += m
    breakdown["hermes:main"] = {"conversations": c, "messages": m}

    # 2. Hermes profiles
    for pdb in sorted(glob.glob(str(HERMES_DIR / "profiles" / "*" / "state.db"))):
        pname = Path(pdb).parent.name
        c, m = ingest_hermes_db(conn, Path(pdb), pname)
        total_convs += c
        total_msgs += m
        breakdown[f"hermes:{pname}"] = {"conversations": c, "messages": m}

    # 3. Hermes webchat
    c, m = ingest_hermes_webchat(conn)
    total_convs += c
    total_msgs += m
    breakdown["hermes:webchat"] = {"conversations": c, "messages": m}

    # 4. AGY transcripts
    c, m = ingest_agy_transcripts(conn)
    total_convs += c
    total_msgs += m
    breakdown["agy:transcripts"] = {"conversations": c, "messages": m}

    # 5. AGY history.jsonl (supplemental)
    c, m = ingest_agy_history_prompts(conn)
    total_convs += c
    total_msgs += m
    breakdown["agy:history"] = {"conversations": c, "messages": m}

    # 6. Memory snapshots
    snaps = ingest_memory_snapshots(conn)
    breakdown["memory_snapshots"] = snaps

    # 7. Rebuild FTS5 index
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
    conn.commit()
    conn.close()

    return {
        "run_id": run_id,
        "started_at": started,
        "finished_at": finished,
        "conversations": total_convs,
        "messages": total_msgs,
        "breakdown": breakdown,
    }


if __name__ == "__main__":
    res = run_full_ingest()
    print(json.dumps(res, indent=2))

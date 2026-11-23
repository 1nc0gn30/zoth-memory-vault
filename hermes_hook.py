#!/usr/bin/env python3
"""
Chronicle Vault — Fast Incremental Sync Hook (Hermes + AGY).
Ingests only conversations modified within the last N hours from ~/.hermes/state.db
and ~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl,
refreshes FTS5, and re-runs categorization + continuity mining.
"""

import argparse
import glob
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from categorizer import run_categorization
from continuity import mine_continuity_items
from db import has_secrets, init_db, rebuild_fts
from ingest import (
    AGY_DIR,
    HERMES_DIR,
    clip_content,
    extract_project_name,
    load_agy_summaries,
    parse_iso_ts,
    summarize_tool_calls,
    ts_to_hour,
    ts_to_iso,
)


def _sync_recent_hermes(conn: sqlite3.Connection, cutoff: float) -> Tuple[int, int]:
    db_path = HERMES_DIR / "state.db"
    source_id = "hermes:main"
    if not db_path.exists():
        return 0, 0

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

    conv_count = 0
    msg_count = 0

    for s in sessions:
        sdict = dict(s)
        raw_id = str(sdict.get("id", ""))
        if not raw_id:
            continue
        conv_id = f"hermes:main:{raw_id}"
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

        if not title:
            title = (
                first_user_preview[:90]
                if first_user_preview
                else f"Hermes {channel} ({raw_id[:16]})"
            )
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
                conv_id,
                raw_id,
                source_id,
                "hermes",
                "main",
                channel,
                title,
                first_user_preview,
                model,
                cwd,
                project,
                parent_id,
                started_at,
                ended_at,
                ts_to_iso(started_at),
                ts_to_hour(started_at),
                user_turns,
                assistant_turns,
                tool_turns,
                len(msg_batch),
                in_tok,
                out_tok,
                conv_has_secrets,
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

    if conv_count > 0:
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
                "hermes",
                "main",
                "Hermes (main)",
                str(db_path),
                totals[0],
                totals[1],
                datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "ok",
            ),
        )
        conn.commit()

    return conv_count, msg_count


def _sync_recent_agy(conn: sqlite3.Connection, cutoff: float) -> Tuple[int, int]:
    source_id = "agy:transcripts"
    pattern = str(
        AGY_DIR / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl"
    )
    all_files = glob.glob(pattern)
    recent_files = []
    for fpath in all_files:
        try:
            if os.path.getmtime(fpath) >= cutoff:
                recent_files.append(fpath)
        except OSError:
            continue

    if not recent_files:
        return 0, 0

    summaries = load_agy_summaries()
    conv_count = 0
    msg_count = 0

    for fpath in sorted(recent_files):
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

                    sec = 1 if has_secrets(clipped) else 0
                    if sec:
                        conv_sec = 1

                    msg_batch.append(
                        (
                            conv_id,
                            seq,
                            role,
                            clipped,
                            tc_summary.split(",")[0].strip() if tc_summary else "",
                            tc_summary,
                            str(obj.get("model") or "") if role == "assistant" else "",
                            ts,
                            ts_to_iso(ts),
                            is_err,
                            len(clipped),
                            sec,
                            "[]",
                        )
                    )
                    seq += 1
        except Exception:
            continue

        if not msg_batch:
            continue

        title = str(smeta.get("title") or "").strip()
        if not title:
            title = (
                first_user_preview[:90]
                if first_user_preview
                else f"AGY Session ({raw_id[:12]})"
            )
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
                conv_id,
                raw_id,
                source_id,
                "agy",
                "agy-cli",
                channel,
                title,
                preview,
                last_model,
                workspace,
                project,
                parent_id,
                started,
                ended,
                ts_to_iso(started),
                ts_to_hour(started),
                u_turns,
                a_turns,
                t_turns,
                len(msg_batch),
                in_tok,
                out_tok,
                conv_sec,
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

    if conv_count > 0:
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
                "agy",
                "transcript",
                "AGY Transcripts",
                str(AGY_DIR / "brain"),
                totals[0],
                totals[1],
                datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "ok",
            ),
        )
        conn.commit()

    return conv_count, msg_count


def sync_recent(hours: float = 24) -> dict:
    """Incrementally sync Hermes + AGY conversations modified in the last `hours`."""
    t0 = time.monotonic()
    cutoff = time.time() - (max(0.0, float(hours)) * 3600.0)
    started_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    conn = init_db()
    h_convs, h_msgs = _sync_recent_hermes(conn, cutoff)
    a_convs, a_msgs = _sync_recent_agy(conn, cutoff)

    total_convs = h_convs + a_convs
    total_msgs = h_msgs + a_msgs

    fts_rebuilt = False
    if total_convs > 0:
        rebuild_fts(conn)
        fts_rebuilt = True

    finished_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    summary = (
        f"Incremental sync ({hours:g}h): {total_convs} conversations "
        f"({h_convs} Hermes, {a_convs} AGY), {total_msgs} messages."
    )
    conn.execute(
        """
        INSERT INTO sync_runs (started_at, finished_at, status, conversations_ingested, messages_ingested, summary)
        VALUES (?, ?, 'ok', ?, ?, ?)
        """,
        (started_iso, finished_iso, total_convs, total_msgs, summary),
    )
    conn.commit()
    conn.close()

    cat_res = run_categorization()
    cont_res = mine_continuity_items()
    elapsed_sec = round(time.monotonic() - t0, 3)

    return {
        "hours": hours,
        "elapsed_seconds": elapsed_sec,
        "hermes": {"conversations": h_convs, "messages": h_msgs},
        "agy": {"conversations": a_convs, "messages": a_msgs},
        "total_conversations": total_convs,
        "total_messages": total_msgs,
        "fts_rebuilt": fts_rebuilt,
        "categorized": cat_res.get("total_categorized", 0),
        "continuity": cont_res,
        "summary": summary,
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Chronicle Vault — Fast incremental sync for recent Hermes + AGY threads."
    )
    ap.add_argument(
        "--hours",
        type=float,
        default=24,
        help="Only ingest conversations modified within the last N hours (default: 24).",
    )
    args = ap.parse_args()
    result = sync_recent(hours=args.hours)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Chronicle Vault — Live Context Recall, Unfinished-Work Risk & Innovation Continuity Engine.
Auto-connects active Hermes & AGY conversations to related past memories, flags repetitive asks,
warns about unfinished / fragile work that might break, and surfaces parked innovation ideas.
"""

import glob
import json
import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from analyzer import RE_AUTO_PROMPT, clean_user_text, make_snippet
from db import get_conn, init_db, redact_secrets

HOME = Path.home()

RE_UNFINISHED = re.compile(
    r"(?i)\b(still\s+(?:broken|failing|missing|todo|unfinished|not\s+working|needs?\s+work)|"
    r"left\s+to\s+do|remaining\s+(?:issue|bug|task|work|blocker)|"
    r"todo:|fixme:|not\s+yet\s+(?:wired|deployed|tested|implemented|fixed)|"
    r"need\s+to\s+come\s+back\s+to|half-?finished|broken\s+on\s+mobile|"
    r"follow-?up\s+(?:needed|required)|known\s+(?:issue|compromise|bug))\b"
)

RE_UNRESOLVED_BLOCKER = re.compile(
    r"(?i)(?:"
    r"\boperation\s+interrupted\b|"
    r"\byour\s+request\s+was\s+not\s+processed\b|"
    r"\bhit\s+the\s+(?:tool-?call|iteration|turn)\s+cap\b|"
    r"\bran\s+out\s+of\s+turns\b|"
    r"\bstill\s+(?:finishing|running|failing|broken|unfinished|pending|exit\s*=\s*1)\b|"
    r"\bcan(?:'t|not)\s+(?:honestly\s+)?claim\s+green\b|"
    r"\bre-?rendering\s+scenes?\b"
    r")"
)

RE_RESOLVED_COMPLETION = re.compile(
    r"(?i)(?:"
    r"\b(?:shipped\s+and\s+live|film\s+is\s+complete|mission\s+closed|all\s+tests\s+pass)\b|"
    r"\b(?:round\s+\d+|phase\s+\d+|step\s+\d+|audit|implementation|enhancements?|build|upgrade|verification)\s+(?:is|are)?\s*(?:complete|completed|done|finished)\b|"
    r"(?:^|[\.\!\?\n]\s*)(?:done|completed|finished|stopped|all\s+done)(?:\s*[\.\!—–\-]|$)|"
    r"\b(?:both\s+(?:now\s+)?resolved|root\s+cause\s+identified\s*&\s*resolved|visual\s+discrepancies\s+are\s+resolved)\b|"
    r"\b(?:fully\s+verified|live\s+and\s+verified|done\s+and\s+verified|finished\s+and\s+verified|"
    r"complete\s+and\s+verified|complete\s+and\s+committed|tested,?\s+and\s+verified|"
    r"merged,?\s+tested,?\s+and\s+verified|checked\s+and\s+verified|fixed,?\s+and\s+re-?verified|"
    r"verified\s+across\s+all\s+viewports|verified\s+deliverable|no\s+action\s+needed|"
    r"final\s+verification\s+is\s+clean|completed\s+with\s+zero\s+errors|"
    r"i\s+have\s+completed\s+the\s+full|all\s+processes\s+and\s+tasks\s+.*\s+verified)\b"
    r")"
)


def _is_session_resolved(tail_msgs) -> bool:
    """
    Conservative check over the last 2-3 assistant messages to avoid flagging
    high-friction sessions that explicitly ended with verified completion.
    Never marks a session resolved if the final assistant message ended mid-tool-call
    or contains an explicit unresolved blocker / interruption.
    """
    asst_msgs = [
        (m["content"] or "").strip()
        for m in tail_msgs
        if m["role"] == "assistant" and m["content"] and len(m["content"].strip()) > 15
    ]
    if not asst_msgs:
        return False

    latest = asst_msgs[0]
    if latest.startswith("[Tool calls:"):
        return False
    if RE_UNRESOLVED_BLOCKER.search(latest) or RE_UNFINISHED.search(latest):
        return False

    prose_asst = [a for a in asst_msgs if not a.startswith("[Tool calls:")][:3]
    return any(RE_RESOLVED_COMPLETION.search(a) for a in prose_asst)

RE_INNOVATION = re.compile(
    r"(?i)\b(idea:|innovation:|we\s+could\s+also|we\s+can\s+also|would\s+be\s+(?:cool|awesome|great)\s+to|"
    r"future\s+(?:upgrade|idea|feature|phase|enhancement)|next\s+we\s+(?:can|could)|"
    r"what\s+if\s+we|roadmap:|phase\s+[23]:|we\s+should\s+(?:build|add|eventually)|"
    r"next\s+steps?:|optional\s+next|want\s+to\s+(?:build|make|create|add)\s+(?:a|an|this)|"
    r"i\s+want\s+to\s+(?:build|make|create)|make\s+an?\s+(?:app|tool|dashboard|agent|bot)|"
    r"upgrade\s+idea|feature\s+idea|new\s+feature)\b"
)

RE_ENTITY = re.compile(
    r"\b(zoth-[a-z0-9\-]+|hermes-[a-z0-9\-]+|nullai-[a-z0-9\-]+|bolt\.diy|hexstrike|"
    r"colibri|zothos|fieldkit|hatch|hush|curb|shodan|remotion|tailscale|"
    r"port\s+\d{4}|:\d{4}|[a-zA-Z0-9_\-]+\.(?:py|js|jsx|mjs|ts|tsx|service|md|db))\b",
    re.I,
)

STOP_QUERY = {
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was", "were",
    "you", "your", "but", "not", "all", "can", "will", "just", "into", "out", "about",
    "what", "when", "where", "which", "who", "how", "there", "their", "they", "them",
    "make", "sure", "need", "want", "keep", "work", "working", "also", "like", "more",
    "very", "some", "into", "then", "than", "here", "there", "please", "could", "would",
    "should", "start", "using", "thing", "things", "stuff", "something", "everything",
}


def extract_entities(text: str) -> List[str]:
    if not text:
        return []
    found = []
    seen = set()
    for m in RE_ENTITY.findall(text):
        tok = m.lower().strip()
        if tok not in seen:
            seen.add(tok)
            found.append(tok)
        if len(found) >= 12:
            break
    return found


def extract_keywords(text: str, limit: int = 8) -> List[str]:
    tokens = re.findall(r"[a-zA-Z0-9_\-\.]{3,28}", (text or "").lower())
    counts = Counter(t for t in tokens if t not in STOP_QUERY and not t.isdigit())
    return [w for w, _ in counts.most_common(limit)]


def mine_continuity_items(conn=None, conv_ids=None, db_path=None) -> dict:
    """Scan consolidated conversations (or a targeted subset) to populate Unfinished Loops & Parked Innovation Ideas."""
    owns_conn = conn is None
    if owns_conn:
        conn = init_db(db_path=db_path)

    try:
        if conv_ids is not None:
            unique_ids = list(dict.fromkeys(conv_ids))
            if not unique_ids:
                return {"unfinished_open": 0, "innovation_open": 0, "total_items": 0}
            placeholders = ",".join("?" for _ in unique_ids)
            preserved = {}
            for r in conn.execute(
                f"SELECT item_type, conversation_id, status FROM continuity_items WHERE status != 'open' AND conversation_id IN ({placeholders})",
                unique_ids,
            ).fetchall():
                preserved[(r["item_type"], r["conversation_id"])] = r["status"]

            conn.execute(
                f"DELETE FROM continuity_items WHERE conversation_id IN ({placeholders})",
                unique_ids,
            )
            convs = conn.execute(
                f"""
                SELECT id, family, channel, title, preview, project, primary_category,
                       outcome_status, friction_score, tool_errors, correction_count,
                       started_at, started_iso
                FROM conversations
                WHERE id IN ({placeholders})
                ORDER BY started_at DESC
                """,
                unique_ids,
            ).fetchall()
        else:
            preserved = {}
            for r in conn.execute("SELECT item_type, conversation_id, status FROM continuity_items WHERE status != 'open'").fetchall():
                preserved[(r["item_type"], r["conversation_id"])] = r["status"]

            conn.execute("DELETE FROM continuity_items")

            convs = conn.execute(
                """
                SELECT id, family, channel, title, preview, project, primary_category,
                       outcome_status, friction_score, tool_errors, correction_count,
                       started_at, started_iso
                FROM conversations
                ORDER BY started_at DESC
                """
            ).fetchall()

        unfinished_batch = []
        innovation_batch = []

        for c in convs:
            cid = c["id"]
            fam = c["family"]
            channel = (c["channel"] or "").lower()
            if channel in ("subagent", "oneshot"):
                continue

            title = redact_secrets(c["title"] or "Untitled session")
            project = c["project"] or "general"
            cat = c["primary_category"] or "General & Quick Ops"
            ts = float(c["started_at"] or 0)
            ts_iso = c["started_iso"] or ""
            friction = float(c["friction_score"] or 0)

            tail_msgs = conn.execute(
                """
                SELECT role, content, timestamp, timestamp_iso
                FROM messages
                WHERE conversation_id=? AND role IN ('user','assistant') AND content IS NOT NULL AND length(content) > 15
                ORDER BY seq DESC
                LIMIT 24
                """,
                (cid,),
            ).fetchall()

            if not tail_msgs:
                continue

            unf_match = None
            unf_snip = ""
            unf_ents = set(extract_entities(f"{title} {c['preview'] or ''}"))
            for m in tail_msgs[:5]:
                txt = clean_user_text(m["content"]) if m["role"] == "user" else m["content"]
                if not txt or RE_AUTO_PROMPT.search(txt):
                    continue
                unf_ents.update(extract_entities(txt[:600]))
                mm = RE_UNFINISHED.search(txt)
                if mm and not unf_match:
                    unf_match = mm
                    unf_snip = redact_secrets(make_snippet(txt, mm, 240))

            is_stalled_high = (c["outcome_status"] == "High-Friction / Stalled" and friction >= 50.0)
            if (unf_match or is_stalled_high) and not _is_session_resolved(tail_msgs):
                sev = "high" if (friction >= 55 or (unf_match and c["tool_errors"] >= 3)) else "medium"
                if not unf_snip:
                    first_txt = clean_user_text(tail_msgs[0]["content"]) if tail_msgs[0]["role"] == "user" else tail_msgs[0]["content"]
                    unf_snip = redact_secrets(
                        f"High-friction/stalled thread (f:{friction}, {c['correction_count']} redirects, {c['tool_errors']} tool errors). Last note: {make_snippet(first_txt, None, 170)}"
                    )
                status = preserved.get(("unfinished", cid), "open")
                unfinished_batch.append((
                    "unfinished", cid, fam, project, cat, title[:120], unf_snip[:320],
                    json.dumps(sorted(unf_ents)[:10]), sev, status, ts, ts_iso
                ))

            user_msgs = conn.execute(
                """
                SELECT content, timestamp, timestamp_iso
                FROM messages
                WHERE conversation_id=? AND role='user' AND content IS NOT NULL AND length(content) > 20
                ORDER BY seq ASC
                LIMIT 40
                """,
                (cid,),
            ).fetchall()
            for m in user_msgs:
                txt = clean_user_text(m["content"])
                if not txt or RE_AUTO_PROMPT.search(txt):
                    continue
                mi = RE_INNOVATION.search(txt)
                if mi:
                    ents = sorted(set(extract_entities(f"{title} {txt[:500]}")))[:10]
                    snip = redact_secrets(make_snippet(txt, mi, 240))
                    status = preserved.get(("innovation", cid), "open")
                    innovation_batch.append((
                        "innovation", cid, fam, project, cat, title[:120], snip[:320],
                        json.dumps(ents), "low", status, ts, ts_iso
                    ))
                    break

        conn.executemany(
            """
            INSERT INTO continuity_items (
                item_type, conversation_id, family, project, category, title, snippet,
                entities_json, severity, status, timestamp, timestamp_iso
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            unfinished_batch[:250] + innovation_batch[:250],
        )
        conn.commit()
        return {
            "unfinished_open": sum(1 for x in unfinished_batch[:250] if x[9] == "open"),
            "innovation_open": sum(1 for x in innovation_batch[:250] if x[9] == "open"),
            "total_items": min(250, len(unfinished_batch)) + min(250, len(innovation_batch)),
        }
    finally:
        if owns_conn:
            conn.close()


VALID_CONTINUITY_STATUSES = {"open", "resolved", "promoted", "dismissed"}


def resolve_continuity_items(
    conn: sqlite3.Connection,
    target: str,
    status: str = "resolved",
    item_type: str = "all",
    limit: int = 20,
) -> dict:
    """
    Update status of matching continuity_items ('resolved', 'dismissed', 'promoted', or 'open').
    `target` may be:
      1) numeric item id (e.g. "42")
      2) exact conversation_id (e.g. "agy:..." or "hermes:main:...")
      3) case-insensitive query matched against title, snippet, project, entities_json, or conversation_id
    """
    clean_target = str(target or "").strip()
    clean_status = str(status or "resolved").strip().lower()
    clean_type = str(item_type or "all").strip().lower()

    if not clean_target:
        return {"error": "target (item id, conversation_id, or query) is required", "updated": 0, "items": []}
    if clean_status not in VALID_CONTINUITY_STATUSES:
        return {
            "error": f"invalid status '{clean_status}'; must be one of {sorted(VALID_CONTINUITY_STATUSES)}",
            "updated": 0,
            "items": [],
        }

    type_sql = " AND item_type = ?" if clean_type in ("unfinished", "innovation") else ""
    type_params = [clean_type] if clean_type in ("unfinished", "innovation") else []

    matched_rows = []
    if clean_target.isdigit():
        matched_rows = conn.execute(
            f"SELECT * FROM continuity_items WHERE id = ?{type_sql}",
            [int(clean_target)] + type_params,
        ).fetchall()

    if not matched_rows:
        matched_rows = conn.execute(
            f"SELECT * FROM continuity_items WHERE conversation_id = ?{type_sql} ORDER BY id ASC",
            [clean_target] + type_params,
        ).fetchall()

    if not matched_rows:
        like_q = f"%{clean_target.lower()}%"
        matched_rows = conn.execute(
            f"""
            SELECT * FROM continuity_items
            WHERE status != ?{type_sql}
              AND (
                LOWER(title) LIKE ?
                OR LOWER(snippet) LIKE ?
                OR LOWER(project) LIKE ?
                OR LOWER(entities_json) LIKE ?
                OR LOWER(conversation_id) LIKE ?
              )
            ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END, timestamp DESC
            LIMIT ?
            """,
            [clean_status] + type_params + [like_q, like_q, like_q, like_q, like_q, max(1, int(limit))],
        ).fetchall()

    if not matched_rows:
        return {"status": clean_status, "target": clean_target, "updated": 0, "items": []}

    ids = [int(r["id"]) for r in matched_rows]
    placeholders = ",".join("?" for _ in ids)
    conn.execute(
        f"UPDATE continuity_items SET status = ? WHERE id IN ({placeholders})",
        [clean_status] + ids,
    )
    conn.commit()
    updated_items = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM continuity_items WHERE id IN ({placeholders}) ORDER BY id ASC",
            ids,
        ).fetchall()
    ]
    return {
        "status": clean_status,
        "target": clean_target,
        "updated": len(updated_items),
        "items": updated_items,
    }


def recall_context(
    conn,
    query: str,
    project: str = "",
    exclude_conv_id: str = "",
    redact: bool = True,
    limit: int = 6,
) -> dict:
    """
    Given a live user prompt, topic, or active conversation text:
    Returns related past Hermes + AGY memories, repetition alerts, breakage warnings,
    parked innovation ideas, and a compact injectable Markdown brief.
    """
    clean_q = (query or "").strip()
    entities = extract_entities(clean_q)
    keywords = extract_keywords(clean_q, limit=8)

    # 1. Retrieve candidate related conversations via FTS5 OR-query + entity/project boost
    fts_terms = list(dict.fromkeys(entities[:4] + keywords[:6]))
    related_scores: Dict[str, float] = Counter()
    conv_map: Dict[str, dict] = {}

    if fts_terms:
        safe_or = " OR ".join('"' + t.replace('"', '""') + '"' for t in fts_terms[:6])
        try:
            rows = conn.execute(
                """
                SELECT DISTINCT c.id, c.family, c.profile, c.title, c.preview, c.project,
                       c.primary_category, c.outcome_status, c.friction_score,
                       c.correction_count, c.started_at, c.started_iso
                FROM conversations c
                JOIN messages_fts f ON f.conversation_id = c.id
                WHERE messages_fts MATCH ?
                ORDER BY c.started_at DESC
                LIMIT 40
                """,
                (safe_or,),
            ).fetchall()
            for r in rows:
                rd = dict(r)
                if rd["id"] == exclude_conv_id:
                    continue
                conv_map[rd["id"]] = rd
                hay = f"{rd['title']} {rd['preview']} {rd['project']} {rd['primary_category']}".lower()
                score = 2.0
                for e in entities:
                    if e in hay:
                        score += 5.0
                for k in keywords:
                    if k in hay:
                        score += 2.0
                if project and rd["project"] == project:
                    score += 4.0
                related_scores[rd["id"]] += score
        except Exception:
            pass

    if project and project != "general":
        for r in conn.execute(
            """
            SELECT id, family, profile, title, preview, project, primary_category,
                   outcome_status, friction_score, correction_count, started_at, started_iso
            FROM conversations
            WHERE project = ? AND id != ?
            ORDER BY started_at DESC
            LIMIT 15
            """,
            (project, exclude_conv_id),
        ).fetchall():
            rd = dict(r)
            conv_map[rd["id"]] = rd
            related_scores[rd["id"]] += 4.5

    top_ids = [cid for cid, _ in related_scores.most_common(limit)]
    related_memories = []
    for cid in top_ids:
        rd = conv_map[cid]
        if redact:
            rd["title"] = redact_secrets(rd["title"])
            rd["preview"] = redact_secrets(rd["preview"])
        rd["relevance"] = round(related_scores[cid], 1)
        related_memories.append(rd)

    # 2. Detect Repetition Alerts (similar topic appearing >= 3 times across history)
    repetition_alerts = []
    if len(related_memories) >= 3:
        high_f = [m for m in related_memories if (m["friction_score"] or 0) >= 25 or (m["correction_count"] or 0) >= 1]
        repetition_alerts.append({
            "type": "recurring_topic",
            "title": f"Recurring Topic Detected ({len(related_memories)}+ related past threads)",
            "detail": (
                f"You've worked on {', '.join(fts_terms[:4])} across Hermes & AGY before"
                + (f" — {len(high_f)} of those threads hit friction or course-corrections." if high_f else ".")
            ),
        })

    # Also check matching standing directives / custom detectors
    for d in conn.execute("SELECT name, query, occurrences, replacement_hint FROM custom_detectors WHERE enabled=1 AND occurrences > 0").fetchall():
        try:
            if re.search(d["query"], clean_q, re.I):
                repetition_alerts.append({
                    "type": "habit_trigger",
                    "title": f"Watchlist Trigger: {d['name']}",
                    "detail": f"Seen {d['occurrences']}× in history. Shift: {d['replacement_hint'] or d['query']}",
                })
        except Exception:
            pass

    # 3. Find Unfinished / Breakage Warnings in related projects, entities, or categories
    rel_projects = {m["project"] for m in related_memories if m.get("project") and m["project"] != "general"}
    if project and project != "general":
        rel_projects.add(project)
    rel_cats = {m["primary_category"] for m in related_memories if m.get("primary_category")}

    breakage_warnings = []
    innovation_ideas = []

    for it in conn.execute(
        "SELECT * FROM continuity_items WHERE status='open' ORDER BY timestamp DESC LIMIT 200"
    ).fetchall():
        item = dict(it)
        if item["conversation_id"] == exclude_conv_id:
            continue
        hay = f"{item['title']} {item['snippet']} {item['project']} {item['entities_json']}".lower()
        match_score = 0
        if item["project"] in rel_projects:
            match_score += 4
        if item["conversation_id"] in top_ids:
            match_score += 5
        for e in entities:
            if e in hay:
                match_score += 3
        for k in keywords[:5]:
            if k in hay:
                match_score += 1
        if match_score < 2:
            continue
        if redact:
            item["title"] = redact_secrets(item["title"])
            item["snippet"] = redact_secrets(item["snippet"])
        item["match_score"] = match_score
        if item["item_type"] == "unfinished":
            breakage_warnings.append(item)
        else:
            innovation_ideas.append(item)

    breakage_warnings.sort(key=lambda x: (-x["match_score"], -x["timestamp"]))
    innovation_ideas.sort(key=lambda x: (-x["match_score"], -x["timestamp"]))
    breakage_warnings = breakage_warnings[:5]
    innovation_ideas = innovation_ideas[:5]

    # 4. Build compact injectable Markdown brief for Hermes / AGY
    brief_lines = [
        "<CHRONICLE_CONTINUITY_BRIEF>",
        f"Query: {clean_q[:140]}",
        f"Entities: {', '.join(entities[:6]) or 'none'} | Keywords: {', '.join(keywords[:6]) or 'none'}",
    ]
    if repetition_alerts:
        brief_lines.append("Repetition / Habit Alerts:")
        for a in repetition_alerts[:3]:
            brief_lines.append(f"  - [{a['title']}] {a['detail']}")
    if breakage_warnings:
        brief_lines.append("Unfinished Work / Breakage Risks (Verify Before Changing):")
        for b in breakage_warnings[:3]:
            brief_lines.append(f"  - [{b['family']}:{b['project']}] {b['title']} — {b['snippet'][:140]}")
    if related_memories:
        brief_lines.append("Related Past Memories:")
        for m in related_memories[:4]:
            brief_lines.append(f"  - [{m['family']}:{m['profile']}] {m['started_iso'][:10]} ({m['outcome_status']}, f:{m['friction_score']}) {m['title'][:80]}")
    if innovation_ideas:
        brief_lines.append("Related Parked Innovation Ideas:")
        for i in innovation_ideas[:3]:
            brief_lines.append(f"  - [{i['project']}] {i['snippet'][:140]}")
    brief_lines.append("</CHRONICLE_CONTINUITY_BRIEF>")

    return {
        "query": clean_q,
        "entities": entities,
        "keywords": keywords,
        "related_memories": related_memories,
        "repetition_alerts": repetition_alerts,
        "breakage_warnings": breakage_warnings,
        "innovation_ideas": innovation_ideas,
        "injectable_brief": "\n".join(brief_lines),
    }


def detect_live_sessions(conn, redact: bool = True) -> dict:
    """
    Inspect the most recently active AGY transcript and Hermes session right now,
    and automatically attach a live continuity recall brief to each!
    """
    active = []

    # 1. Latest AGY transcript by mtime with a real USER_INPUT
    agy_files = glob.glob(str(HOME / ".gemini" / "antigravity-cli" / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl"))
    if agy_files:
        for latest_agy in sorted(agy_files, key=os.path.getmtime, reverse=True)[:15]:
            raw_id = Path(latest_agy).parent.parent.parent.name
            last_user = ""
            try:
                with open(latest_agy, "r", errors="replace") as fh:
                    for line in fh:
                        if '"USER_INPUT"' in line:
                            obj = json.loads(line)
                            if obj.get("type") == "USER_INPUT":
                                last_user = clean_user_text(obj.get("content") or "")
            except Exception:
                pass
            if last_user:
                recall = recall_context(conn, last_user, exclude_conv_id=f"agy:{raw_id}", redact=redact, limit=5)
                active.append({
                    "family": "agy",
                    "conversation_id": f"agy:{raw_id}",
                    "latest_prompt": redact_secrets(last_user[:240]) if redact else last_user[:240],
                    "modified_at": datetime.fromtimestamp(os.path.getmtime(latest_agy), tz=timezone.utc).astimezone().isoformat(timespec="seconds"),
                    "recall": recall,
                })
                break

    # 2. Latest Hermes session from ~/.hermes/state.db (read-only), ordered by latest message / ended_at / started_at
    hdb = HOME / ".hermes" / "state.db"
    if hdb.exists():
        try:
            src = sqlite3.connect(f"file:{hdb}?mode=ro", uri=True, timeout=5)
            src.row_factory = sqlite3.Row
            row = src.execute(
                """
                SELECT s.id, s.title, s.cwd, s.started_at, s.ended_at,
                       COALESCE(
                           (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id),
                           s.ended_at,
                           s.started_at
                       ) AS last_activity_ts
                FROM sessions s
                WHERE s.source='cli'
                ORDER BY last_activity_ts DESC
                LIMIT 1
                """
            ).fetchone()
            if row:
                msg = src.execute(
                    "SELECT content FROM messages WHERE session_id=? AND role='user' AND content IS NOT NULL ORDER BY id DESC LIMIT 1",
                    (row["id"],),
                ).fetchone()
                prompt = (msg["content"] if msg else row["title"]) or ""
                src.close()
                last_ts = float(row["last_activity_ts"] or row["ended_at"] or row["started_at"] or 0)
                recall = recall_context(conn, f"{row['title'] or ''} {prompt[:300]}", exclude_conv_id=f"hermes:main:{row['id']}", redact=redact, limit=5)
                active.append({
                    "family": "hermes",
                    "conversation_id": f"hermes:main:{row['id']}",
                    "latest_prompt": redact_secrets(prompt[:240]) if redact else prompt[:240],
                    "modified_at": datetime.fromtimestamp(last_ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds"),
                    "recall": recall,
                })
            else:
                src.close()
        except Exception:
            pass

    return {"active_sessions": active}


def preflight_prompt(conn, draft: str, redact: bool = True) -> dict:
    """
    Analyze a draft user prompt BEFORE sending it to Hermes or AGY:
    - Scores clarity/scope (0..100)
    - Flags multi-ask stacking, unbounded scope, or missing verifiable done-criteria
    - Auto-attaches live continuity recall (past memories, breakage warnings, parked ideas)
    - Emits a tightened, structured version ready to copy-paste
    """
    text = (draft or "").strip()
    recall = recall_context(conn, text, redact=redact, limit=4)
    checks = []
    score = 100

    if len(text) < 20:
        checks.append({"level": "warn", "title": "Very short prompt", "advice": "Add the target repo/file or expected verifiable outcome so the agent doesn't spend turns guessing."})
        score -= 18

    if len(text) > 450 and (text.count("\n") >= 3 or text.count("?") >= 2):
        checks.append({"level": "warn", "title": "Multi-ask stacking detected", "advice": "Close with a numbered 1-2-3 checklist so the agent doesn't drop tail requirements."})
        score -= 15

    if re.search(r"(?i)\b(fix everything|all of them|do it all|make it perfect|every single)\b", text):
        checks.append({"level": "warn", "title": "Unbounded scope phrase", "advice": "Anchor to 1–3 concrete deliverables or one tool at a time for higher first-pass accuracy."})
        score -= 15

    has_target = bool(recall["entities"]) or bool(re.search(r"[/\\][\w\-\.]+|:\d{4}|\.\w{2,4}\b", text))
    if not has_target:
        checks.append({"level": "info", "title": "No explicit file/port/repo path", "advice": "Naming the target repo or URL cuts agent discovery turns in half."})
        score -= 10

    has_verify = bool(re.search(r"(?i)\b(verify|test|screenshot|curl|status|check|build|pass|exit code)\b", text))
    if not has_verify:
        checks.append({"level": "info", "title": "No explicit verification gate", "advice": "Add 'Verify with <check>' so the agent proves the fix before declaring done."})
        score -= 8

    if recall["breakage_warnings"]:
        checks.append({
            "level": "danger",
            "title": f"{len(recall['breakage_warnings'])} unfinished / fragile loop(s) in this area",
            "advice": f"Review before editing: {recall['breakage_warnings'][0]['title']}",
        })
        score -= 10

    if not checks:
        checks.append({"level": "ok", "title": "High-leverage prompt structure", "advice": "Clear scope and target — ready to send directly."})

    # Build tightened template suggestion
    tightened_lines = [text]
    if not has_verify:
        tightened_lines.append("")
        tightened_lines.append("Done when: changes are verified with a real check (command/API output or screenshot) and zero regressions.")
    if recall["breakage_warnings"]:
        b0 = recall["breakage_warnings"][0]
        tightened_lines.append(f"Guardrail: preserve working state related to '{b0['title'][:70]}'.")

    return {
        "score": max(20, score),
        "checks": checks,
        "tightened_prompt": "\n".join(tightened_lines),
        "recall": recall,
    }


if __name__ == "__main__":
    res = mine_continuity_items()
    print(json.dumps(res, indent=2))

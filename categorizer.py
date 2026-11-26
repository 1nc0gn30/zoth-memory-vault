#!/usr/bin/env python3
"""
Chronicle Vault — Deep 3-Axis Conversation Categorizer & Taxonomy Engine.
Classifies every consolidated Hermes & AGY conversation across:
  1. primary_category  (10 domain buckets tailored to Neal's real ecosystem)
  2. intent_type       (Build / Bugfix / UI Polish / Audit / Ops / Research / Media)
  3. outcome_status    (Clean Ship / Resolved After Redirect / High-Friction / Exploratory)
"""

import json
import re
from collections import Counter
from typing import Dict, List, Tuple

from db import get_conn, init_db

DOMAIN_RULES: List[Tuple[str, re.Pattern, int]] = [
    ("Zoth Studio & Arsenal", re.compile(r"\b(zoth-studio|zoth studio|toolsdata|arsenal|bolt\.diy|zoth-ui-kit|zoth-scaffold|sovereignworkstation|antipode|zoth-webgen)\b", re.I), 4),
    ("Hermes & Agent Fleet", re.compile(r"\b(hermes|colibri|agy|antigravity|subagent|swarm|chronicle vault|memory vault|neuro-memory|mcp server|soul\.md|memory\.md|user\.md|skill\.md|orchestrator|webchat)\b", re.I), 3),
    ("Commerce & Growth", re.compile(r"\b(hatch|hush|curb|etsy|shopify|stripe|printify|gelato|storefront|checkout|seo|aeo|ig ads|instagram|product listing|pricing|margins|catalog)\b", re.I), 4),
    ("Security & Recon", re.compile(r"\b(hexstrike|shodan|yara|pentest|red-team|vuln|firewall|secrets vault|envguard|handshake|aircrack|audit security|recon|payload|entropy)\b", re.I), 4),
    ("Hardware & Mobile", re.compile(r"\b(esp32|pixel|android|termux|fieldkit|arduino|ttyacm|usb-jtag|lattice-bot|firmware|apk|gradle|ble|wifi)\b", re.I), 4),
    ("Media, Motion & 3D", re.compile(r"\b(remotion|showreel|mp4|webm|ffmpeg|3d scene|three\.js|webgl|shader|audio|synth|lufs|video|image gen|contact sheet|datamosh|braille|dither|poster)\b", re.I), 3),
    ("OS, Infra & DevOps", re.compile(r"\b(zothos|zoth-os|squashfs|iso|systemd|tailscale|netlify|docker|nginx|port \d{4}|daemon|chroot|splash screen|balena|linux|kernel|kde|xfce|ollama|gpu)\b", re.I), 3),
    ("Web & UI Craft", re.compile(r"\b(landing page|website|light mode|dark mode|contrast|viewport|mobile|tablet|desktop|screenshot|capture\.mjs|css|html|react|vite|typography|font|layout|header|footer|button|hero)\b", re.I), 2),
    ("Research & Strategy", re.compile(r"\b(obsidian|canvas|roadmap|architecture|plan|strategy|compare|comparison|report|documentation|readme|wiki|digest|pattern)\b", re.I), 2),
]

INTENT_RULES: List[Tuple[str, re.Pattern]] = [
    ("Bugfix / Debug", re.compile(r"\b(fix|broken|error|bug|crash|fail|404|500|blank|not working|debug|troubleshoot|issue|restore|repair)\b", re.I)),
    ("UI Polish / Design", re.compile(r"\b(design|ui|ux|style|polish|light mode|dark mode|contrast|motion|animation|layout|responsive|font|theme|visual|screenshot)\b", re.I)),
    ("Audit / Verify", re.compile(r"\b(audit|verify|check|inspect|review|test|guardrail|smoke test|parity|lint|validate)\b", re.I)),
    ("Ops / Deploy", re.compile(r"\b(deploy|netlify|systemd|service|restart|build|sync|install|port|server|daemon|iso|release|ship)\b", re.I)),
    ("Content / Media", re.compile(r"\b(video|showreel|image|poster|audio|render|mp4|thumbnail|copy|ad|instagram|script)\b", re.I)),
    ("Build / Feature", re.compile(r"\b(build|create|make|add|implement|scaffold|upgrade|enhance|consolidate|integrate|wire|new)\b", re.I)),
    ("Research / Plan", re.compile(r"\b(plan|research|explore|compare|explain|how does|what is|find|list|summarize|analyze)\b", re.I)),
]


def ensure_taxonomy_columns(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
    if "primary_category" not in cols:
        conn.execute("ALTER TABLE conversations ADD COLUMN primary_category TEXT DEFAULT 'General & Quick Ops'")
    if "intent_type" not in cols:
        conn.execute("ALTER TABLE conversations ADD COLUMN intent_type TEXT DEFAULT 'Build / Feature'")
    if "outcome_status" not in cols:
        conn.execute("ALTER TABLE conversations ADD COLUMN outcome_status TEXT DEFAULT 'Exploratory / Short'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conv_cat ON conversations(primary_category)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conv_outcome ON conversations(outcome_status)")
    conn.commit()


def classify_domain(title: str, preview: str, project: str, sample_text: str) -> str:
    scores: Dict[str, int] = Counter()
    # Weighted zones: title & project carry 3x weight, preview 2x, body sample 1x
    zones = [
        (f"{title} {project}", 3),
        (preview, 2),
        (sample_text, 1),
    ]
    for text, mult in zones:
        if not text:
            continue
        for label, pat, weight in DOMAIN_RULES:
            hits = len(pat.findall(text))
            if hits:
                scores[label] += min(hits, 6) * weight * mult

    if not scores:
        return "General & Quick Ops"
    best, top_score = scores.most_common(1)[0]
    return best if top_score >= 3 else "General & Quick Ops"


def classify_intent(title: str, preview: str) -> str:
    hay = f"{title} {preview}"
    scores: Dict[str, int] = Counter()
    for label, pat in INTENT_RULES:
        hits = len(pat.findall(hay))
        if hits:
            scores[label] += hits
    if not scores:
        return "Research / Plan"
    return scores.most_common(1)[0][0]


def classify_outcome(user_turns: int, assistant_turns: int, corrections: int, stalls: int, tool_errors: int, friction: float) -> str:
    if user_turns <= 1 and assistant_turns <= 1:
        return "Exploratory / Short"
    if friction >= 35.0 or stalls >= 4 or tool_errors >= 6:
        return "High-Friction / Stalled"
    if corrections >= 1:
        return "Resolved After Redirect"
    return "Clean Ship"


def categorize_conversations(conn, conv_ids=None) -> dict:
    ensure_taxonomy_columns(conn)
    if conv_ids is not None:
        unique_ids = list(dict.fromkeys(conv_ids))
        if not unique_ids:
            return {"total_categorized": 0, "categories": [], "intents": [], "outcomes": []}
        placeholders = ",".join("?" for _ in unique_ids)
        convs = conn.execute(
            f"""
            SELECT id, title, preview, project, user_turns, assistant_turns,
                   correction_count, stall_chains, tool_errors, friction_score
            FROM conversations
            WHERE id IN ({placeholders})
            """,
            unique_ids,
        ).fetchall()
    else:
        convs = conn.execute(
            """
            SELECT id, title, preview, project, user_turns, assistant_turns,
                   correction_count, stall_chains, tool_errors, friction_score
            FROM conversations
            """
        ).fetchall()

    cat_counts = Counter()
    intent_counts = Counter()
    outcome_counts = Counter()
    updates = []

    for c in convs:
        cid = c["id"]
        sample_rows = conn.execute(
            "SELECT substr(content, 1, 350) FROM messages WHERE conversation_id=? AND role IN ('user','assistant') AND content IS NOT NULL ORDER BY seq ASC LIMIT 4",
            (cid,),
        ).fetchall()
        sample_text = " ".join(r[0] or "" for r in sample_rows)

        dom = classify_domain(c["title"] or "", c["preview"] or "", c["project"] or "", sample_text)
        intent = classify_intent(c["title"] or "", c["preview"] or "")
        outcome = classify_outcome(
            int(c["user_turns"] or 0),
            int(c["assistant_turns"] or 0),
            int(c["correction_count"] or 0),
            int(c["stall_chains"] or 0),
            int(c["tool_errors"] or 0),
            float(c["friction_score"] or 0),
        )

        cat_counts[dom] += 1
        intent_counts[intent] += 1
        outcome_counts[outcome] += 1
        updates.append((dom, intent, outcome, cid))

    if updates:
        conn.executemany(
            "UPDATE conversations SET primary_category=?, intent_type=?, outcome_status=? WHERE id=?",
            updates,
        )
        conn.commit()

    return {
        "total_categorized": len(updates),
        "categories": cat_counts.most_common(),
        "intents": intent_counts.most_common(),
        "outcomes": outcome_counts.most_common(),
    }


def run_categorization(db_path=None) -> dict:
    conn = init_db(db_path=db_path)
    try:
        return categorize_conversations(conn, conv_ids=None)
    finally:
        conn.close()


def get_taxonomy_summary(conn) -> dict:
    ensure_taxonomy_columns(conn)
    categories = [
        dict(r)
        for r in conn.execute(
            """
            SELECT primary_category as category,
                   COUNT(*) as sessions,
                   COALESCE(SUM(total_messages), 0) as messages,
                   ROUND(AVG(friction_score), 1) as avg_friction,
                   COALESCE(SUM(correction_count), 0) as corrections,
                   COALESCE(SUM(stall_chains), 0) as stalls
            FROM conversations
            GROUP BY primary_category
            ORDER BY sessions DESC
            """
        ).fetchall()
    ]
    intents = [
        dict(r)
        for r in conn.execute(
            """
            SELECT intent_type as intent,
                   COUNT(*) as sessions,
                   ROUND(AVG(friction_score), 1) as avg_friction
            FROM conversations
            GROUP BY intent_type
            ORDER BY sessions DESC
            """
        ).fetchall()
    ]
    outcomes = [
        dict(r)
        for r in conn.execute(
            """
            SELECT outcome_status as outcome,
                   COUNT(*) as sessions,
                   ROUND(AVG(friction_score), 1) as avg_friction
            FROM conversations
            GROUP BY outcome_status
            ORDER BY sessions DESC
            """
        ).fetchall()
    ]
    return {"categories": categories, "intents": intents, "outcomes": outcomes}


if __name__ == "__main__":
    print(json.dumps(run_categorization(), indent=2))

#!/usr/bin/env python3
"""
Chronicle Vault — Weekly Trend & Respectful Workflow Coaching Digest.
Tracks whether friction, stalling, redirects, and late-night strain are improving week-over-week,
and generates a concise, evidence-backed Markdown brief.
"""

from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List

from db import get_conn


def compute_digest(conn) -> dict:
    rows = conn.execute(
        """
        SELECT id, family, started_at, started_iso, hour_of_day,
               user_turns, assistant_turns, correction_count,
               stall_chains, tool_errors, fluff_count, friction_score, tags_json
        FROM conversations
        WHERE started_at > 0
        ORDER BY started_at ASC
        """
    ).fetchall()

    weeks: Dict[str, dict] = defaultdict(lambda: {
        "week": "",
        "sessions": 0,
        "hermes": 0,
        "agy": 0,
        "friction_sum": 0.0,
        "corrections": 0,
        "stalls": 0,
        "late_night": 0,
        "high_leverage": 0,
    })

    day_friction = []
    night_friction = []

    for r in rows:
        ts = float(r["started_at"] or 0)
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
            iso_year, iso_week, _ = dt.isocalendar()
            wkey = f"{iso_year}-W{iso_week:02d}"
        except Exception:
            continue

        w = weeks[wkey]
        w["week"] = wkey
        w["sessions"] += 1
        if r["family"] == "hermes":
            w["hermes"] += 1
        else:
            w["agy"] += 1
        fr = float(r["friction_score"] or 0)
        w["friction_sum"] += fr
        w["corrections"] += int(r["correction_count"] or 0)
        w["stalls"] += int(r["stall_chains"] or 0)

        h = int(r["hour_of_day"]) if r["hour_of_day"] is not None else -1
        if 0 <= h <= 4:
            w["late_night"] += 1
            night_friction.append(fr)
        elif 5 <= h <= 23:
            day_friction.append(fr)

        tags = r["tags_json"] or ""
        if "high-leverage" in tags:
            w["high_leverage"] += 1

    weekly_list = []
    for wk in sorted(weeks.keys())[-12:]:
        w = weeks[wk]
        s = max(1, w["sessions"])
        weekly_list.append({
            "week": wk,
            "sessions": w["sessions"],
            "hermes": w["hermes"],
            "agy": w["agy"],
            "avg_friction": round(w["friction_sum"] / s, 1),
            "corrections": w["corrections"],
            "stalls": w["stalls"],
            "late_night_pct": round((w["late_night"] / s) * 100, 1),
            "high_leverage_pct": round((w["high_leverage"] / s) * 100, 1),
        })

    day_avg = round(sum(day_friction) / max(1, len(day_friction)), 1)
    night_avg = round(sum(night_friction) / max(1, len(night_friction)), 1)

    # Top friction pattern & top strength
    top_friction = conn.execute(
        "SELECT title, occurrences, affected_sessions, suggested_shift FROM patterns WHERE polarity IN ('remove','friction') AND occurrences > 0 ORDER BY impact_score DESC, occurrences DESC LIMIT 3"
    ).fetchall()
    top_strength = conn.execute(
        "SELECT title, occurrences, affected_sessions, suggested_shift FROM patterns WHERE polarity = 'strength' AND occurrences > 0 LIMIT 1"
    ).fetchone()
    top_openers = conn.execute(
        "SELECT phrase, count, sessions FROM phrase_stats WHERE bucket='agent_opener' ORDER BY count DESC LIMIT 5"
    ).fetchall()
    active_rules = conn.execute("SELECT COUNT(*) FROM rules WHERE enabled=1").fetchone()[0]

    # Build respectful executive coaching highlights
    highlights = []
    if top_friction:
        tf = top_friction[0]
        highlights.append({
            "label": "HIGHEST-LEVERAGE FIX",
            "title": tf["title"],
            "detail": f"{tf['occurrences']:,} occurrences across {tf['affected_sessions']} sessions. {tf['suggested_shift']}",
        })
    if top_openers:
        op_str = ", ".join(f'"{o["phrase"]}" ({o["count"]}×)' for o in top_openers[:3])
        highlights.append({
            "label": "RHETORICAL NOISE TO STRIP",
            "title": "Repetitive Agent Narration Openers",
            "detail": f"Most repeated agent openers: {op_str}. Stripping step-by-step narration sharpens every thread.",
        })
    highlights.append({
        "label": "SUSTAINABILITY SIGNAL",
        "title": f"Daytime ({day_avg}) vs. Late-Night ({night_avg}) Friction",
        "detail": (
            f"Sessions started 00:00–04:59 average {night_avg} friction vs. {day_avg} during 05:00–23:59 "
            f"({len(night_friction)} late-night sessions tracked)."
        ),
    })
    if top_strength:
        highlights.append({
            "label": "WHAT ALREADY WORKS",
            "title": f"{top_strength['affected_sessions']} Zero-Friction Sessions",
            "detail": top_strength["suggested_shift"],
        })

    # Markdown digest
    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    md_lines = [
        "# Chronicle Vault — Workflow Coaching Digest",
        f"_Generated {now} · Active Standing Rules: {active_rules}_",
        "",
        "## Key Coaching Signals",
    ]
    for h in highlights:
        md_lines.append(f"- **{h['label']} — {h['title']}**: {h['detail']}")
    md_lines.extend(["", "## Weekly Trajectory", "| Week | Sessions | Avg Friction | Redirects | Stalls | Late-Night % | Zero-Friction % |", "|---|---:|---:|---:|---:|---:|---:|"])
    for w in weekly_list:
        md_lines.append(
            f"| {w['week']} | {w['sessions']} | {w['avg_friction']} | {w['corrections']} | {w['stalls']} | {w['late_night_pct']}% | {w['high_leverage_pct']}% |"
        )
    md_lines.append("")

    return {
        "generated_at": now,
        "day_avg_friction": day_avg,
        "night_avg_friction": night_avg,
        "night_sessions": len(night_friction),
        "active_rules": active_rules,
        "weekly": weekly_list,
        "highlights": highlights,
        "markdown": "\n".join(md_lines),
    }


RECOMMENDED_STARTER_RULES = [
    {
        "pattern_id": "agent_stalling_probe_chains",
        "scope": "agent",
        "target_file": "MEMORY.md",
        "title": "Anti-Stalling Rule (Max 2 Discovery Turns)",
        "remove_phrase": "6+ consecutive read/check probes before editing",
        "replace_with": "Batch discovery into 1–2 parallel turns, then apply the fix immediately and verify once.",
        "directive": "Batch read-only discovery into at most 2 parallel turns. As soon as the root cause is known, apply the fix immediately instead of running extra confirmatory probes.",
    },
    {
        "pattern_id": "rhetoric_narration_openers",
        "scope": "rhetoric",
        "target_file": "HERMES_SOUL",
        "title": "Strip Narration & Filler Openers",
        "remove_phrase": "'Checking the...', 'Reading the...', 'Great question!', 'Certainly!'",
        "replace_with": "Lead directly with the concrete action, root cause, or verified result.",
        "directive": "Never open replies with performative pleasantries or step-by-step narration ('Checking the...', 'Reading the...', 'Great question!', 'Let's dive in'). Start with the substance.",
    },
    {
        "pattern_id": "detector:permission_seeking",
        "scope": "agent",
        "target_file": "HERMES_SOUL",
        "title": "Execute Directly When Intent Is Clear",
        "remove_phrase": "'Would you like me to...', 'Shall I proceed...'",
        "replace_with": "Apply safe, reversible improvements directly; ask only when blocked on an irreversible decision.",
        "directive": "Do not ask permission ('Would you like me to...', 'Shall I proceed...') when the user's intent is clear and the action is safe and reversible. Execute and verify.",
    },
    {
        "pattern_id": "user_repeated_directives",
        "scope": "both",
        "target_file": "MEMORY.md",
        "title": "Canonical Standing Operational Guardrails",
        "remove_phrase": "Re-stating visual checks, port safety, and real-code rules every session",
        "replace_with": "Enforce visual verification, live API protection, and zero-mock logic by default.",
        "directive": "Standing defaults for every project: (1) Ship real working logic with zero fake placeholders. (2) Never replace live API servers with static http.server. (3) Verify UI visually across mobile/tablet/desktop before reporting done.",
    },
    {
        "pattern_id": "rhetoric_hype_adjectives",
        "scope": "rhetoric",
        "target_file": "AGY_RULES",
        "title": "Concrete Copy Over Marketing Hype & Bloat",
        "remove_phrase": "'revolutionary', 'world-class', 'cutting-edge', 'seamless', wall-of-text recaps",
        "replace_with": "Crisp 3–6 bullet summaries with exact paths, numbers, and verified checks.",
        "directive": "Ban hype adjectives ('revolutionary', 'world-class', 'cutting-edge', 'seamless', 'next-gen') and avoid wall-of-text summaries. Report concrete mechanics, links, and verified results.",
    },
    {
        "pattern_id": "agent_stalling_probe_chains",
        "scope": "agent",
        "target_file": "AGY_RULES",
        "title": "Zero Stalling & Direct Verification Gate",
        "remove_phrase": "6+ read-only probes before editing, or declaring 'Done' without running a real check",
        "replace_with": "Batch discovery into 1–2 parallel turns, apply the fix, and cite exact observed verification output.",
        "directive": "Batch initial discovery into at most 2 parallel turns, apply the fix as soon as the root cause is known, and never declare 'Done' or 'Fixed' without citing a real executed check (exit code, API response, or screenshot).",
    },
    {
        "pattern_id": "sustainability_late_night_marathons",
        "scope": "user",
        "target_file": "USER.md",
        "title": "Sustainable Cadence & Single-Focus Execution",
        "remove_phrase": "Late-night sweeping multi-repo refactors (00:00–04:59 friction averages +38% higher)",
        "replace_with": "Prefer scoped, single-repo deliverables with explicit 1–3 item checklists during late hours.",
        "directive": "User prefers fast, direct execution with zero filler narration and single-focus work blocks. During late-night sessions (00:00–04:59), keep changes tightly scoped, reversible, and verified step-by-step.",
    },
    {
        "pattern_id": "continuity_auto_recall_hermes",
        "scope": "agent",
        "target_file": "MEMORY.md",
        "title": "Auto-Connect Past Memories Before Non-Trivial Work",
        "remove_phrase": "Starting work blind without checking unfinished loops or past failures on the same repo",
        "replace_with": "Run `zoth-memory-vault recall \"<topic or repo>\"` before major edits to surface related threads, breakage risks, and parked ideas.",
        "directive": "When a conversation touches an existing repo, tool, or recurring topic, run `zoth-memory-vault recall \"<topic or repo>\"` (or GET http://127.0.0.1:8161/api/continuity/recall?q=...) to auto-connect past Hermes + AGY memories, flag repetitive asks, warn about unfinished/fragile work that could break, and keep parked innovation ideas on track.",
    },
    {
        "pattern_id": "continuity_auto_recall_agy",
        "scope": "agent",
        "target_file": "AGY_RULES",
        "title": "Auto-Connect Past Memories Before Non-Trivial Work",
        "remove_phrase": "Starting work blind without checking unfinished loops or past failures on the same repo",
        "replace_with": "Run `zoth-memory-vault recall \"<topic or repo>\"` before major edits to surface related threads, breakage risks, and parked ideas.",
        "directive": "Before non-trivial changes on an existing repo or recurring topic, run `zoth-memory-vault recall \"<topic or repo>\"` to auto-connect related past Hermes + AGY conversations, proactively warn the user about unfinished work that could break, flag repetitive asks, and surface related innovation ideas.",
    },
]


def seed_recommended_rules(conn) -> dict:
    existing_titles = {r[0] for r in conn.execute("SELECT title FROM rules").fetchall()}
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    added = 0
    for r in RECOMMENDED_STARTER_RULES:
        if r["title"] in existing_titles:
            continue
        conn.execute(
            """
            INSERT INTO rules (pattern_id, scope, target_file, title, directive, remove_phrase, replace_with, enabled, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,1,?,?)
            """,
            (
                r["pattern_id"], r["scope"], r["target_file"], r["title"],
                r["directive"], r["remove_phrase"], r["replace_with"], now, now,
            ),
        )
        added += 1
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM rules WHERE enabled=1").fetchone()[0]
    return {"added": added, "active_rules": total}


if __name__ == "__main__":
    import json
    c = get_conn(readonly=True)
    d = compute_digest(c)
    c.close()
    print(d["markdown"])

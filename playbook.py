#!/usr/bin/env python3
"""
Chronicle Vault — Personal Playbook & Failure Post-Mortem Synthesis Engine.
Extracts:
  1. Golden Prompts: real, concise, zero/minimal-friction human prompts from Clean Ship sessions
     diversified across distinct primary_category domains (excluding subagent/oneshot channels).
  2. Post-Mortems: top 10 highest-friction stalled threads with verified turning-point snippets
     and concrete 1-sentence lessons learned.
  3. Markdown export for crisp personal playbook review.
"""

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from analyzer import RE_AUTO_PROMPT, RE_CORRECTION, clean_user_text, make_snippet
from db import get_conn, redact_secrets

RE_TITLE_TAG = re.compile(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>", re.I)
RE_ACTION_VERB = re.compile(
    r"(?i)\b(build|create|make|fix|remove|clean|find|look|connect|stream|monitor|execute|update|prompt|set|give|turn|check|add|ensure|start|deploy|wire|audit|compare)\b"
)
RE_TARGET_REF = re.compile(
    r"(?i)(?:^|[\s'\"`])(/[\w.\-/]+|https?://\S+)|"
    r"\b([\w\-]+\.(?:md|py|js|jsx|ts|tsx|app|tech|pro|db|sh)|"
    r"zoth|hermes|agy|netlify|tailscale|scotts electric|hush|hatch|curb|bolt|webgen|pixel|orchestrator|zothos|zothnet|signal)\b"
)
RE_CONSTRAINT = re.compile(
    r"(?i)\b(without|only|make sure|stay|must|just say|don't|do not|never|keep|no\s+\w+|always)\b"
)

SYNTHETIC_PREFIXES = (
    "[system",
    "[context compaction",
    "[prior context",
    "[important:",
    "[out-of-band",
    "you've reached the maximum number of tool-calling iterations",
    "<chronicle_continuity_brief>",
    "generate one image using your image generation tool",
    "read this carefully before taking any action",
    "my name is neal frazier",
    "──(",
    "{",
    "reply with ",
    "bility check",
)

TRIVIAL_PROMPTS = {
    "echo test",
    "hey",
    "hi",
    "yo",
    "agy",
    "watsup",
    "whatsup",
    "yes",
    "no",
    "ok",
    "okay",
    "continue",
    "linked",
    "option b",
    "sure sounds good",
    "send me token",
    "i need token",
    "hermes config",
}


def _clean_title(raw_title: str, fallback: str = "Untitled session") -> str:
    txt = RE_TITLE_TAG.sub(" ", raw_title or "")
    txt = RE_AUTO_PROMPT.sub("", txt)
    txt = " ".join(txt.split()).strip(" :-")
    if not txt or txt.startswith("{"):
        return fallback
    return txt[:110] + ("…" if len(txt) > 110 else "")


def _is_noise_user_message(text: str) -> bool:
    if not text:
        return True
    stripped = text.strip()
    if len(stripped) < 24:
        return True
    if RE_AUTO_PROMPT.search(stripped):
        return True
    low = stripped.lower()
    if any(low.startswith(pref) for pref in SYNTHETIC_PREFIXES):
        return True
    if low in TRIVIAL_PROMPTS:
        return True
    if low.startswith("http://") or low.startswith("https://"):
        if " " not in low:
            return True
    if "zoth-webchat/token" in low or "reply.back with the token" in low:
        return True
    return False


def _score_golden_prompt(prompt: str, conv: dict, msg_index: int) -> float:
    length = len(prompt)
    score = 0.0

    # Favor crisp, self-contained prompts (45..320 chars)
    if 45 <= length <= 320:
        score += 36.0
    elif 321 <= length <= 520:
        score += 24.0
    elif 24 <= length < 45:
        score += 12.0
    elif 521 <= length <= 860:
        score += 10.0
    else:
        score -= 15.0

    # Strict zero-friction preference
    fr = float(conv["friction_score"] or 0.0)
    if fr == 0.0:
        score += 32.0
    elif fr <= 5.0:
        score += 16.0
    else:
        score += 4.0

    # Structural prompt quality signals
    if RE_TARGET_REF.search(prompt):
        score += 14.0
    if RE_ACTION_VERB.search(prompt):
        score += 10.0
    if RE_CONSTRAINT.search(prompt):
        score += 10.0

    # Initiating message gets a natural preference over mid-thread follow-ups
    if msg_index == 0:
        score += 6.0

    # Prefer sessions with real engagement without runaway mega-thread lengths
    if int(conv["assistant_turns"] or 0) > 0:
        score += 6.0
    if 1 <= int(conv["user_turns"] or 0) <= 12:
        score += 4.0

    return score


def _explain_why_it_worked(prompt: str, user_turns: int, friction: float) -> str:
    reasons: List[str] = []
    if RE_TARGET_REF.search(prompt):
        reasons.append("anchors to a concrete file, repo, or system target")
    if RE_CONSTRAINT.search(prompt):
        reasons.append("states an explicit boundary or constraint")
    if RE_ACTION_VERB.search(prompt):
        reasons.append("leads with a single clear action")
    if not reasons:
        reasons.append("states the outcome directly without prompt bloat")

    turn_word = "turn" if user_turns == 1 else "turns"
    fr_label = "zero friction" if friction == 0.0 else f"{friction:.1f}/100 friction"
    size_adj = "Concise" if len(prompt) <= 220 else ("Focused" if len(prompt) <= 450 else "Structured")
    return (
        f"{size_adj} {len(prompt)}-char ask that {', '.join(reasons[:2])}; "
        f"shipped in {user_turns} user {turn_word} with {fr_label} and 0 redirects."
    )


def _extract_golden_prompts(conn, redact: bool, target_count: int = 14) -> List[dict]:
    rows = conn.execute(
        """
        SELECT id, family, channel, primary_category, title, user_turns, assistant_turns,
               total_messages, tool_errors, correction_count, stall_chains, friction_score
        FROM conversations
        WHERE outcome_status = 'Clean Ship'
          AND LOWER(COALESCE(channel, '')) NOT IN ('subagent', 'oneshot')
          AND COALESCE(correction_count, 0) = 0
          AND COALESCE(stall_chains, 0) = 0
          AND COALESCE(friction_score, 0) <= 15.0
          AND COALESCE(user_turns, 0) BETWEEN 1 AND 30
          AND COALESCE(total_messages, 0) <= 250
        ORDER BY friction_score ASC, user_turns ASC, started_at DESC
        """
    ).fetchall()

    candidates_by_cat: Dict[str, List[Tuple[float, dict]]] = defaultdict(list)
    seen_prompts = set()

    for r in rows:
        cid = r["id"]
        # Guard against freshly re-ingested active sessions whose errors haven't been re-analyzed
        err_cnt = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE conversation_id = ? AND is_error = 1",
            (cid,),
        ).fetchone()[0]
        if err_cnt >= 2:
            continue

        user_msgs = conn.execute(
            "SELECT content FROM messages WHERE conversation_id = ? AND role = 'user' ORDER BY seq ASC LIMIT 8",
            (cid,),
        ).fetchall()

        best_msg: Optional[Tuple[float, str]] = None
        has_real_correction = False
        for idx, m in enumerate(user_msgs):
            cleaned = clean_user_text(m["content"] or "")
            if not cleaned:
                continue
            if idx > 0 and not _is_noise_user_message(cleaned) and RE_CORRECTION.search(cleaned):
                has_real_correction = True
                break
            if _is_noise_user_message(cleaned):
                continue
            sc = _score_golden_prompt(cleaned, r, idx)
            if best_msg is None or sc > best_msg[0]:
                best_msg = (sc, cleaned)

        if has_real_correction or best_msg is None:
            continue

        score, raw_prompt = best_msg
        dedup_key = " ".join(raw_prompt.lower().split())[:100]
        if dedup_key in seen_prompts:
            continue
        seen_prompts.add(dedup_key)

        prompt_text = raw_prompt if len(raw_prompt) <= 420 else make_snippet(raw_prompt, max_len=360)
        title_clean = _clean_title(r["title"] or "", fallback=make_snippet(raw_prompt, max_len=70))
        if redact:
            prompt_text = redact_secrets(prompt_text)
            title_clean = redact_secrets(title_clean)

        item = {
            "conversation_id": cid,
            "family": r["family"],
            "category": r["primary_category"] or "General & Quick Ops",
            "title": title_clean,
            "prompt_text": prompt_text,
            "why_it_worked": _explain_why_it_worked(
                raw_prompt, int(r["user_turns"] or 1), float(r["friction_score"] or 0.0)
            ),
            "user_turns": int(r["user_turns"] or 0),
            "friction_score": round(float(r["friction_score"] or 0.0), 1),
        }
        candidates_by_cat[item["category"]].append((score, item))

    # Sort candidates inside each domain by score DESC
    for cat in candidates_by_cat:
        candidates_by_cat[cat].sort(key=lambda pair: (-pair[0], pair[1]["friction_score"]))

    # Round-robin selection across distinct categories for domain diversity (target 12-15)
    ordered_cats = sorted(
        candidates_by_cat.keys(),
        key=lambda c: (-candidates_by_cat[c][0][0], c),
    )

    selected: List[dict] = []
    cat_cursors = {c: 0 for c in ordered_cats}
    max_per_cat = 3

    while len(selected) < target_count:
        progressed = False
        for cat in ordered_cats:
            idx = cat_cursors[cat]
            if idx < len(candidates_by_cat[cat]) and idx < max_per_cat:
                selected.append(candidates_by_cat[cat][idx][1])
                cat_cursors[cat] = idx + 1
                progressed = True
                if len(selected) >= target_count:
                    break
        if not progressed:
            break

    return selected


def _extract_turning_point(conn, conv_id: str, redact: bool) -> Tuple[str, str]:
    """Return (turning_point_snippet, raw_failure_signal_text)."""
    msgs = conn.execute(
        """
        SELECT seq, role, content, tool_name, tool_calls_summary, is_error, flags_json
        FROM messages
        WHERE conversation_id = ?
          AND (flags_json != '[]' OR is_error = 1)
        ORDER BY seq ASC
        LIMIT 120
        """,
        (conv_id,),
    ).fetchall()

    # Priority 1: Real human redirect/correction (ignoring synthetic compaction/system turns)
    for m in msgs:
        if m["role"] == "user":
            cleaned = clean_user_text(m["content"] or "")
            if not cleaned or _is_noise_user_message(cleaned):
                continue
            mc = RE_CORRECTION.search(cleaned)
            if mc or "correction" in (m["flags_json"] or ""):
                snip = make_snippet(cleaned, mc, max_len=240)
                if redact:
                    snip = redact_secrets(snip)
                return f"User redirect (seq {m['seq']}): {snip}", cleaned

    # Priority 2: Explicit consecutive tool error loop or first informative tool failure
    fallback_tool_err = None
    for m in msgs:
        if m["role"] == "tool" and m["is_error"]:
            content = m["content"] or ""
            low = content.lower()
            # Skip noisy wrapper outputs that exited 0 without actual failure signatures
            if "command exited with code 0" in low and not any(
                k in low for k in ("error:", "traceback", "failed", "not found", "cannot", "exception")
            ):
                continue
            tname = m["tool_name"] or "tool"
            snip = make_snippet(content, max_len=240)
            if redact:
                snip = redact_secrets(snip)
            candidate = (f"Tool failure [{tname}] (seq {m['seq']}): {snip}", content)
            if "no output from the command" in low:
                if fallback_tool_err is None:
                    fallback_tool_err = candidate
                continue
            return candidate
    if fallback_tool_err is not None:
        return fallback_tool_err

    # Priority 3: First stall-chain assistant turn
    for m in msgs:
        if "stall-chain" in (m["flags_json"] or ""):
            content = (m["content"] or "").strip()
            tcs = m["tool_calls_summary"] or m["tool_name"] or "read/probe tools"
            if content and not content.startswith("[Tool calls:"):
                snip = make_snippet(content, max_len=240)
            else:
                snip = f"6+ consecutive read/probe turns without edits ({tcs})."
            if redact:
                snip = redact_secrets(snip)
            return f"Stall chain (seq {m['seq']}): {snip}", content or tcs

    return "Compounding probe chains and tool retries prevented clean convergence.", ""


def _synthesize_lesson(conv: dict, signal_text: str) -> str:
    corr = int(conv["correction_count"] or 0)
    stalls = int(conv["stall_chains"] or 0)
    errs = int(conv["tool_errors"] or 0)
    cat = conv["primary_category"] or "General & Quick Ops"
    low = (signal_text or "").lower()

    # Specific failure-mode diagnosis -> concrete 1-sentence lesson
    if "no such file or directory" in low or "file does not exist" in low or "cannot read" in low:
        return (
            f"Verify exact file paths and directory layout in a single initial listing before running {stalls} probe chains across {errs} failed file reads."
        )
    if "/dev/tty" in low or "wearable" in low or "glasses" in low or "gradle" in low or "incompatible types" in low:
        return (
            f"Validate hardware device availability and native SDK/Gradle build prerequisites up front before looping across {errs} build or connection failures."
        )
    if "api error" in low or "context deadline exceeded" in low or "stream idle timeout" in low:
        return (
            f"Checkpoint long-running {cat} tasks into smaller resumable sub-steps with explicit timeouts so upstream stream drops do not trigger {stalls} retry chains."
        )
    if "lint" in low or "syntax" in low:
        return (
            f"Run an incremental syntax/lint check on small file edits immediately rather than writing huge bundles that trigger {errs} downstream tool errors."
        )
    if corr >= 15:
        return (
            f"Lock down a testable 3-point acceptance checklist before starting multi-hour {cat} builds so {corr} mid-run user redirects do not derail execution."
        )
    if stalls >= errs and stalls >= 20:
        return (
            f"Cap read-only discovery at 2 batched turns and begin editing immediately instead of burning context across {stalls} consecutive probe chains."
        )
    return (
        f"Enforce a 2-strike halt-and-diagnose rule on failing commands in {cat} instead of repeating broken calls across {errs} tool errors."
    )


def _extract_post_mortems(conn, redact: bool, limit: int = 10) -> List[dict]:
    rows = conn.execute(
        """
        SELECT id, family, channel, primary_category, title, friction_score,
               correction_count, stall_chains, tool_errors, fluff_count, total_messages
        FROM conversations
        WHERE outcome_status = 'High-Friction / Stalled'
        ORDER BY friction_score DESC,
                 (correction_count * 16.0 + stall_chains * 14.0 + tool_errors * 3.5 + fluff_count * 2.5) DESC,
                 total_messages DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()

    items: List[dict] = []
    for r in rows:
        cid = r["id"]
        turning_snip, signal_txt = _extract_turning_point(conn, cid, redact=redact)
        title_clean = _clean_title(r["title"] or "")
        if redact:
            title_clean = redact_secrets(title_clean)

        items.append({
            "conversation_id": cid,
            "family": r["family"],
            "category": r["primary_category"] or "General & Quick Ops",
            "title": title_clean,
            "friction_score": round(float(r["friction_score"] or 0.0), 1),
            "correction_count": int(r["correction_count"] or 0),
            "stall_chains": int(r["stall_chains"] or 0),
            "tool_errors": int(r["tool_errors"] or 0),
            "turning_point_snippet": turning_snip,
            "lesson_learned": _synthesize_lesson(r, signal_txt),
        })

    return items


def build_playbook(conn, redact: bool = True) -> dict:
    """Build Personal Playbook combining Golden Prompts and Stalled Thread Post-Mortems."""
    golden = _extract_golden_prompts(conn, redact=redact, target_count=14)
    post_mortems = _extract_post_mortems(conn, redact=redact, limit=10)

    counts = conn.execute(
        """
        SELECT
            SUM(CASE WHEN outcome_status = 'Clean Ship' THEN 1 ELSE 0 END) AS clean_ship_pool,
            SUM(CASE WHEN outcome_status = 'High-Friction / Stalled' THEN 1 ELSE 0 END) AS stalled_pool
        FROM conversations
        """
    ).fetchone()

    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    distinct_cats = sorted({g["category"] for g in golden})

    return {
        "generated_at": now,
        "redacted": bool(redact),
        "summary": {
            "golden_prompts_count": len(golden),
            "distinct_categories": len(distinct_cats),
            "categories_covered": distinct_cats,
            "post_mortems_count": len(post_mortems),
            "clean_ship_pool": int(counts["clean_ship_pool"] or 0),
            "stalled_pool": int(counts["stalled_pool"] or 0),
        },
        "golden_prompts": golden,
        "post_mortems": post_mortems,
    }


def export_playbook_markdown(conn, redact: bool = True) -> str:
    """Export a crisp Markdown Personal Playbook from Chronicle Vault data."""
    pb = build_playbook(conn, redact=redact)
    s = pb["summary"]

    lines: List[str] = [
        "# Chronicle Vault — Personal Playbook",
        (
            f"_Generated {pb['generated_at']} · "
            f"{s['golden_prompts_count']} Golden Prompts across {s['distinct_categories']} domains · "
            f"{s['post_mortems_count']} High-Friction Post-Mortems "
            f"(Clean Ship pool: {s['clean_ship_pool']}, Stalled pool: {s['stalled_pool']})_"
        ),
        "",
        "## Golden Prompts (Zero- & Low-Friction Wins)",
        "",
    ]

    for idx, g in enumerate(pb["golden_prompts"], start=1):
        quoted_prompt = "\n  > ".join(g["prompt_text"].splitlines())
        lines.extend([
            f"### {idx}. [{g['category']}] {g['title']}",
            (
                f"- **Session**: `{g['conversation_id']}` (`{g['family']}`) · "
                f"**User Turns**: {g['user_turns']} · **Friction**: {g['friction_score']}/100"
            ),
            f"- **Prompt**:\n  > {quoted_prompt}",
            f"- **Why it worked**: {g['why_it_worked']}",
            "",
        ])

    lines.extend([
        "## Failure Post-Mortems (Top Stalled Threads)",
        "",
    ])

    for idx, pm in enumerate(pb["post_mortems"], start=1):
        lines.extend([
            f"### {idx}. [{pm['category']}] {pm['title']}",
            (
                f"- **Session**: `{pm['conversation_id']}` (`{pm['family']}`) · "
                f"**Friction**: {pm['friction_score']}/100 · "
                f"**Redirects**: {pm['correction_count']} · "
                f"**Stall Chains**: {pm['stall_chains']} · "
                f"**Tool Errors**: {pm['tool_errors']}"
            ),
            f"- **Turning Point**: `{pm['turning_point_snippet']}`",
            f"- **Lesson Learned**: {pm['lesson_learned']}",
            "",
        ])

    lines.extend([
        "## Core Operating Rules Distilled",
        "- **Lead with target + constraint**: Name the exact file, repo, or boundary in under 350 characters to eliminate discovery drift.",
        "- **Cap discovery at 2 parallel turns**: Move straight from locating the root cause to editing and verifying once.",
        "- **Two-strike error halt**: Stop after 2 consecutive tool failures, inspect the real path/environment error, and change approach.",
        "- **Checkpoint multi-hour runs**: Split large builds into verified increments before context compaction erases active state.",
        "",
    ])

    return "\n".join(lines)


if __name__ == "__main__":
    c = get_conn(readonly=True)
    try:
        playbook = build_playbook(c, redact=True)
    finally:
        c.close()
    print(json.dumps(playbook, indent=2))

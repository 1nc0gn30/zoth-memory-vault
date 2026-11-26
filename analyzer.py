#!/usr/bin/env python3
"""
Chronicle Vault — Respectful Pattern Mining & Workflow Intelligence Engine.
Analyzes consolidated Hermes + AGY conversations to surface:
  1. User workflow & prompting patterns (corrections, repeated directives, high-leverage wins, cadence)
  2. AI agent friction patterns (premature "done", stalling probe chains, tool error loops, apologies, bloat)
  3. Rhetorical & copy hygiene (sycophancy openers, hype adjectives, filler to remove)
  4. Sustainability signals (late-night marathons, rapid context switching, token/retry hotspots)
"""

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Tuple

from db import get_conn, init_db

# --- Compiled Pattern Matchers ---

RE_CORRECTION = re.compile(
    r"(?i)(?:^|\b)(no[,\s]+(?:that'?s|it'?s|don'?t|do not|stop|wait|not)|"
    r"still\s+(?:broken|not\s+working|failing|blank|empty|404|wrong|missing)|"
    r"didn'?t\s+(?:work|fix|change|update|save)|"
    r"doesn'?t\s+work|isn'?t\s+working|not\s+working|"
    r"why\s+did\s+you|i\s+already\s+(?:told|said|asked)|"
    r"stop\s+(?:doing|trying|asking|probing|repeating)|"
    r"don'?t\s+(?:fake|mock|lie|skip|kill|overwrite|touch|change)|"
    r"you\s+(?:missed|forgot|broke|ignored|didn'?t)|"
    r"that'?s\s+(?:wrong|not\s+what\s+i|broken))"
)

RE_SYCOPHANCY = re.compile(
    r"(?i)^\s*(?:great\s+question!?|excellent\s+question!?|certainly!?|absolutely!?|"
    r"of\s+course!?|sure\s+thing!?|i'?d\s+be\s+happy\s+to|i'?d\s+love\s+to|"
    r"happy\s+to\s+help|thank\s+you\s+for\s+(?:asking|sharing|clarifying)|"
    r"that'?s\s+a\s+(?:great|fantastic|awesome|wonderful)\s+(?:idea|point|question)|"
    r"let'?s\s+dive\s+(?:right\s+)?in)"
)

RE_HYPE_SLOP = re.compile(
    r"(?i)\b(revolutionary|game-?changer|world-?class|cutting-?edge|next-?gen|"
    r"seamless(?:ly)?|unparalleled|groundbreaking|bespoke\s+synergy|"
    r"supercharge|elevate\s+your|reimagine|unlock\s+the\s+power)\b"
)

RE_APOLOGY = re.compile(
    r"(?i)\b(i\s+apologize|my\s+apologies|sorry\s+for\s+(?:the\s+)?(?:confusion|oversight|delay|trouble|mistake|error)|"
    r"i'?m\s+sorry\s+(?:about|for)\s+that|apologies\s+for\s+the)\b"
)

RE_PREMATURE_DONE = re.compile(
    r"(?i)\b(all\s+done|fixed\s+and\s+verified|everything\s+is\s+(?:working|ready|fixed|live)|"
    r"completed\s+successfully|should\s+(?:now\s+)?work|is\s+now\s+(?:live|fixed|working|ready)|"
    r"^done\.|successfully\s+deployed)\b"
)

RE_HEDGING = re.compile(
    r"(?i)\b(it\s+seems\s+like\s+it\s+might|you\s+might\s+want\s+to\s+try|"
    r"potentially\s+could|it'?s\s+possible\s+that\s+maybe|"
    r"i\s+believe\s+this\s+should|in\s+theory\s+this\s+should|"
    r"if\s+you\s+want,\s+i\s+can\s+also|let\s+me\s+know\s+if\s+you'?d\s+like\s+me\s+to\s+check)\b"
)

RE_REPEATED_DIRECTIVES = [
    ("screenshot / visual verification", re.compile(r"(?i)\b(screenshot|capture\.mjs|visually\s+check|verify\s+the\s+ui|check\s+mobile|viewports?)\b")),
    ("no fake / real working utility", re.compile(r"(?i)\b(no\s+fake|real\s+working|not\s+placeholder|don'?t\s+fake|no\s+mock|actually\s+work)\b")),
    ("don't kill running servers / ports", re.compile(r"(?i)\b(don'?t\s+kill|keep\s+running|already\s+running|port\s+\d{4}|http\.server)\b")),
    ("no paywalls / open access", re.compile(r"(?i)\b(no\s+paywall|remove\s+paywall|buy\s+us\s+a\s+coffee|free\s+and\s+open|unlocked)\b")),
    ("fix immediately / stop stalling", re.compile(r"(?i)\b(just\s+fix|apply\s+the\s+fix|stop\s+checking|stop\s+probing|do\s+it\s+now)\b")),
    ("rebuild & sync dist", re.compile(r"(?i)\b(npm\s+run\s+build|sync\s+dist|/opt/zoth-studio|restart\s+service)\b")),
    ("keep fonts / theme / light mode", re.compile(r"(?i)\b(light\s+mode|dark\s+mode|don'?t\s+change\s+font|contrast|gold\s+palette)\b")),
]

PATTERN_CATALOG = [
    {
        "id": "user_course_corrections",
        "category": "user",
        "polarity": "friction",
        "title": "Course-Correction & Redirect Turns",
        "subtitle": "Moments where you had to step in to stop, redirect, or correct an agent mid-run.",
        "what_happens": "You frequently spend turns correcting agent assumptions, broken outputs, or drifted scope ('still broken', 'no, don't', 'why did you', 'i already told you').",
        "why_it_matters": "Every redirect burns context window, time, and mental energy. Most redirects cluster around 3–4 repeatable guardrails that can be codified once.",
        "suggested_shift": "Convert your top recurring corrections into short, testable acceptance criteria at the top of a task (or permanent lines in USER.md / AGY rules).",
        "rule_template": "## Pre-Action Acceptance Check\nBefore editing or declaring done, verify the exact failure condition and confirm zero regressions against the user's stated constraints.",
    },
    {
        "id": "user_repeated_directives",
        "category": "user",
        "polarity": "watch",
        "title": "Repeated Standing Directives",
        "subtitle": "Preferences and operational rules you keep re-typing across separate sessions.",
        "what_happens": "The same core instructions (real working code, visual verification, protecting running daemons, open-access UI, theme contrast) reappear across many Hermes and AGY threads.",
        "why_it_matters": "Re-stating standing standards costs attention and invites inconsistency whenever you forget to mention one.",
        "suggested_shift": "Consolidate these recurring directives into a single shared canonical rules file loaded by both Hermes (MEMORY.md/USER.md) and AGY.",
        "rule_template": "## Canonical Standing Directives\n1. Ship real working logic (zero fake placeholders).\n2. Never replace live API servers with static http.server.\n3. Verify UI visually across mobile/tablet/desktop before reporting done.",
    },
    {
        "id": "user_multi_ask_stacking",
        "category": "user",
        "polarity": "watch",
        "title": "Multi-Ask Prompt Stacking",
        "subtitle": "Long single prompts bundling 4+ distinct goals, fixes, and design requests together.",
        "what_happens": "When a single message stacks several unrelated bugs, features, and layout tweaks (>600 chars with multiple sentences/tasks), agents routinely drop the last 1–2 items.",
        "why_it_matters": "Dropped tail-requirements trigger follow-up correction loops and half-finished builds.",
        "suggested_shift": "Keep the rich context, but close multi-part prompts with a 3-bullet numbered checklist ('Done = 1, 2, 3') so the agent treats every item as a gate.",
        "rule_template": "## Multi-Ask Checklist Protocol\nWhen a user prompt contains multiple requests, extract a numbered checklist in the first step and check off every item explicitly before concluding.",
    },
    {
        "id": "user_high_leverage_prompts",
        "category": "user",
        "polarity": "strength",
        "title": "High-Leverage Prompting Wins",
        "subtitle": "Clear, focused sessions that resolved cleanly with zero corrections and minimal retries.",
        "what_happens": "These sessions paired a concrete goal, exact path or symptom, and clear done-state — resulting in fast, low-friction execution.",
        "why_it_matters": "Studying what already works best in your own history is the fastest way to make your workflow sustainably stronger.",
        "suggested_shift": "Reuse these prompt structures as lightweight templates for recurring tasks (bug triage, UI polish, service audits).",
        "rule_template": "## High-Leverage Prompt Template\nGoal: <1 sentence> | Target: <file/URL/port> | Constraint: <what not to break> | Done when: <verifiable check>.",
    },
    {
        "id": "agent_premature_done",
        "category": "agent",
        "polarity": "remove",
        "title": "Premature 'Done / Fixed' Claims",
        "subtitle": "Agent declares success immediately before you report it's still broken or incomplete.",
        "what_happens": "An assistant message claims 'Done', 'Fixed', or 'Everything is working', and your very next turn reports an error, blank screen, or missing piece.",
        "why_it_matters": "Unverified completion claims erode trust and force you to act as manual QA.",
        "suggested_shift": "Require every agent to cite the exact command output, HTTP status, or screenshot check that proved the fix before using completion language.",
        "rule_template": "## Verification Gate (No Premature Done)\nNever say 'Done', 'Fixed', or 'Working' without executing and citing a concrete verification check (exit code, API response, or rendered screenshot).",
    },
    {
        "id": "agent_stalling_probe_chains",
        "category": "agent",
        "polarity": "remove",
        "title": "Stalling / Over-Probing Chains",
        "subtitle": "Long chains of 5+ consecutive read/inspect tool calls without taking action.",
        "what_happens": "Agents run repetitive read-only checks, directory listings, or confirmatory probes in sequence even after the root cause is already visible.",
        "why_it_matters": "Directly conflicts with your standing preference: 'apply the fix as soon as it is known — long chains of confirmatory probes read as stalling.'",
        "suggested_shift": "Batch initial discovery into 1–2 parallel turns, then transition immediately to implementing the fix and verifying once.",
        "rule_template": "## Anti-Stalling Rule\nBatch read-only discovery into at most 2 parallel turns. As soon as the root cause is known, apply the fix immediately instead of running extra confirmatory probes.",
    },
    {
        "id": "agent_tool_error_loops",
        "category": "agent",
        "polarity": "remove",
        "title": "Tool-Call Error & Retry Loops",
        "subtitle": "3+ consecutive tool/command failures inside a single session (thrashing).",
        "what_happens": "Agents repeatedly invoke failing commands, wrong paths, or broken flags without pausing to inspect the actual error message or environment.",
        "why_it_matters": "Retry loops waste tokens, overheat CPU, and pollute context with stack traces.",
        "suggested_shift": "Enforce a 2-strike rule: after 2 consecutive tool failures on the same step, stop, read the exact error, and change strategy instead of retrying.",
        "rule_template": "## Two-Strike Error Recovery\nIf a command or tool call fails twice in a row, halt retries, diagnose the root cause from stderr, and switch strategy rather than thrashing.",
    },
    {
        "id": "agent_apology_loops",
        "category": "agent",
        "polarity": "remove",
        "title": "Apology Loops Without Root-Cause Fix",
        "subtitle": "Agents repeatedly apologizing ('I apologize for the confusion / oversight') mid-thread.",
        "what_happens": "Instead of stating what broke and fixing it cleanly, agents pad responses with apologetic prose.",
        "why_it_matters": "Apologies add zero engineering value and clutter your reading flow.",
        "suggested_shift": "Ban filler apologies across all agent system prompts. Replace with: 'Root cause: X. Fix applied: Y. Verified: Z.'",
        "rule_template": "## Zero-Apology Engineering Output\nSkip apologies ('I apologize', 'Sorry for the confusion'). State the root cause in 1 line, apply the fix, and show verification.",
    },
    {
        "id": "agent_wall_of_text",
        "category": "agent",
        "polarity": "watch",
        "title": "Wall-of-Text Response Bloat",
        "subtitle": "Overly long assistant replies (>3,500 chars) when a concise summary was needed.",
        "what_happens": "Agents dump multi-page explanations, restate unchanged code, or narrate every micro-step instead of giving a crisp summary with links.",
        "why_it_matters": "Cognitive load compounds over long sessions; dense walls of text hide the 2 lines that actually matter.",
        "suggested_shift": "Default to concise bullet summaries (What changed, Verification result, Next step) unless deep documentation is explicitly requested.",
        "rule_template": "## Concise Default Output\nKeep final responses crisp: 3–6 bullets covering changes, verification, and any open decision. Put deep reports in artifacts/docs, not chat walls.",
    },
    {
        "id": "agent_hedging_uncertainty",
        "category": "agent",
        "polarity": "remove",
        "title": "Unverified Hedging & Speculation",
        "subtitle": "Agents guessing ('it seems like it might', 'in theory this should') instead of checking.",
        "what_happens": "Agents offer speculative explanations or ask 'let me know if you'd like me to check' when they already have tools to verify in 2 seconds.",
        "why_it_matters": "Pushes verification work back onto you and slows momentum.",
        "suggested_shift": "Instruct agents to verify facts directly with tools and report observed truth — never guess when a 1-second check exists.",
        "rule_template": "## Verify, Don't Hedge\nNever speculate ('in theory', 'should work', 'let me know if you want me to check') when you have tool access to verify directly.",
    },
    {
        "id": "rhetoric_sycophancy_openers",
        "category": "rhetoric",
        "polarity": "remove",
        "title": "Sycophantic & Filler Openers",
        "subtitle": "Rhetorical padding ('Great question!', 'Certainly!', 'I'd be happy to', 'Let's dive in').",
        "what_happens": "Agents open replies with performative enthusiasm or boilerplate pleasantries before addressing the actual request.",
        "why_it_matters": "Dilutes signal-to-noise across hundreds of daily turns.",
        "suggested_shift": "Strip all canned openers from Hermes SOUL.md and AGY rules — lead immediately with the answer, action, or diff.",
        "rule_template": "## Strip Filler Openers\nNever open with 'Great question!', 'Certainly!', 'Absolutely!', 'I'd be happy to', or 'Let's dive in'. Start directly with the substance.",
    },
    {
        "id": "rhetoric_hype_adjectives",
        "category": "rhetoric",
        "polarity": "remove",
        "title": "Marketing Hype & AI-Slop Adjectives",
        "subtitle": "Empty buzzwords ('revolutionary', 'world-class', 'cutting-edge', 'seamless', 'game-changer').",
        "what_happens": "Agents inject generic hype adjectives into UI copy, READMEs, and status summaries.",
        "why_it_matters": "Makes real engineering look like generic AI templates (and directly violates Design Director §6: 'Cut adjectives').",
        "suggested_shift": "Replace adjectives with concrete facts: latency numbers, offline/local guarantees, exact capabilities.",
        "rule_template": "## Concrete Copy Over Hype\nBan buzzwords ('revolutionary', 'world-class', 'cutting-edge', 'seamless', 'next-gen'). Describe concrete mechanics and verified metrics instead.",
    },
    {
        "id": "sustainability_late_night_marathons",
        "category": "sustainability",
        "polarity": "watch",
        "title": "Late-Night Marathon Friction Windows",
        "subtitle": "Sessions started between 00:00 and 05:00 local time and how their friction compares to daytime.",
        "what_happens": "Deep late-night coding/agent sessions accumulate higher retry rates, more course-corrections, and longer context drift.",
        "why_it_matters": "Protecting your energy and sleep makes your engineering output dramatically stronger and more sustainable long-term.",
        "suggested_shift": "Use late-night windows for autonomous batch runs or clear checklists — save architectural refactors and live deployments for rested hours.",
        "rule_template": "## Sustainable Session Hygiene\nAfter midnight, favor scoped, reversible tasks with automated verification over sweeping multi-repo refactors.",
    },
    {
        "id": "sustainability_context_switching",
        "category": "sustainability",
        "polarity": "watch",
        "title": "Rapid Multi-Project Context Switching",
        "subtitle": "Days where work fragments across 4+ different repositories or tools.",
        "what_happens": "Jumping rapidly between multiple repos in a single day increases half-finished threads and repeated onboarding explanations.",
        "why_it_matters": "Fragmented focus lowers completion depth and raises agent confusion across workspaces.",
        "suggested_shift": "Anchor each block to 1–2 primary repos (matching your one-tool-at-a-time protocol) and park side ideas in the Vault Rules/Notes queue.",
        "rule_template": "## Single-Focus Work Blocks\nFinish and verify one tool/repo slice end-to-end before switching context to another repository.",
    },
]


RE_USER_REQ_EXTRACT = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.I)
RE_META_STRIP = re.compile(r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>[\s\S]*$", re.I)
RE_AUTO_PROMPT = re.compile(r"(?i)^\s*(?:\[SYSTEM|\[AUTO|\[CRON|You are an autonomous|Task:\s|Continue from|Still MISSING:|##\s+Context)")


def clean_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = RE_USER_REQ_EXTRACT.search(raw)
    if m:
        return m.group(1).strip()
    return RE_META_STRIP.sub("", raw).strip()


def make_snippet(text: str, match_obj=None, max_len: int = 240) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean
    if match_obj:
        start = max(0, match_obj.start() - 60)
        end = min(len(clean), start + max_len)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(clean) else ""
        return f"{prefix}{clean[start:end]}{suffix}"
    return clean[:max_len] + "…"


def _score_conversation_messages(c, msgs):
    """Score a single conversation's messages and return (metrics_dict, conv_tags, msg_flag_updates, hits)."""
    cid = c["id"]
    fam = c["family"]
    channel = (c["channel"] or "").lower()
    is_human_session = channel not in ("subagent", "oneshot")
    title = c["title"] or ""
    started_at = float(c["started_at"] or 0)
    started_iso = c["started_iso"] or ""
    hour = int(c["hour_of_day"]) if c["hour_of_day"] is not None else -1

    corr_count = 0
    fluff_count = 0
    tool_errors = 0
    stall_chains = 0
    consec_tool_reads = 0
    consec_tool_errors = 0
    prev_assistant_claimed_done = None
    conv_tags = set()
    msg_flag_updates = []
    hits = []
    directive_hits = []

    for m in msgs:
        mid = m["id"]
        role = m["role"]
        content = m["content"] or ""
        ts = float(m["timestamp"] or started_at or 0)
        ts_iso = m["timestamp_iso"] or started_iso
        flags = []

        if role == "user":
            consec_tool_reads = 0
            consec_tool_errors = 0
            utext = clean_user_text(content)
            if not utext or not is_human_session or RE_AUTO_PROMPT.search(utext):
                continue

            mc = RE_CORRECTION.search(utext)
            if mc:
                corr_count += 1
                flags.append("correction")
                conv_tags.add("course-correction")
                hits.append(("user_course_corrections", cid, mid, fam, role, mc.group(0), make_snippet(utext, mc), ts, ts_iso, title))

                if prev_assistant_claimed_done is not None:
                    am_id, am_phrase, am_snip, am_ts, am_iso = prev_assistant_claimed_done
                    hits.append(("agent_premature_done", cid, am_id, fam, "assistant", am_phrase, am_snip, am_ts, am_iso, title))
                    conv_tags.add("premature-done")
            prev_assistant_claimed_done = None

            for dlabel, dpat in RE_REPEATED_DIRECTIVES:
                md = dpat.search(utext)
                if md:
                    directive_hits.append(dlabel)
                    flags.append("standing-directive")
                    hits.append(("user_repeated_directives", cid, mid, fam, role, dlabel, make_snippet(utext, md), ts, ts_iso, title))
                    break

            if len(utext) > 450 and (utext.count("\n") >= 3 or utext.count("?") >= 2 or len(re.findall(r"\band\s+also\b|\balso\b|\band\s+make\s+sure\b", utext, re.I)) >= 2):
                flags.append("multi-ask")
                conv_tags.add("multi-ask")
                hits.append(("user_multi_ask_stacking", cid, mid, fam, role, f"{len(utext)} chars", make_snippet(utext), ts, ts_iso, title))

        elif role == "assistant":
            consec_tool_errors = 0

            ms = RE_SYCOPHANCY.search(content)
            if ms:
                fluff_count += 1
                flags.append("sycophancy")
                hits.append(("rhetoric_sycophancy_openers", cid, mid, fam, role, ms.group(0), make_snippet(content, ms), ts, ts_iso, title))

            mh = RE_HYPE_SLOP.search(content)
            if mh and "banned hype" not in content.lower():
                fluff_count += 1
                flags.append("hype-slop")
                hits.append(("rhetoric_hype_adjectives", cid, mid, fam, role, mh.group(0), make_snippet(content, mh), ts, ts_iso, title))

            ma = RE_APOLOGY.search(content)
            if ma:
                fluff_count += 1
                flags.append("apology")
                conv_tags.add("apology")
                hits.append(("agent_apology_loops", cid, mid, fam, role, ma.group(0), make_snippet(content, ma), ts, ts_iso, title))

            mhd = RE_HEDGING.search(content)
            if mhd:
                fluff_count += 1
                flags.append("hedging")
                hits.append(("agent_hedging_uncertainty", cid, mid, fam, role, mhd.group(0), make_snippet(content, mhd), ts, ts_iso, title))

            if len(content) > 3500 and not content.startswith("[Tool calls:"):
                flags.append("wall-of-text")
                hits.append(("agent_wall_of_text", cid, mid, fam, role, f"{len(content):,} chars", make_snippet(content), ts, ts_iso, title))

            mpd = RE_PREMATURE_DONE.search(content)
            if mpd and not content.startswith("[Tool calls:"):
                prev_assistant_claimed_done = (mid, mpd.group(0), make_snippet(content, mpd), ts, ts_iso)

            tcs = (m["tool_calls_summary"] or "").lower()
            if tcs and any(k in tcs for k in ("read_file", "grep", "find", "list", "search", "terminal", "run_command")) and not any(k in tcs for k in ("edit", "write", "patch", "generate")):
                consec_tool_reads += 1
                if consec_tool_reads == 6:
                    stall_chains += 1
                    flags.append("stall-chain")
                    conv_tags.add("stall-chain")
                    hits.append(("agent_stalling_probe_chains", cid, mid, fam, role, f"6+ probe chain ({tcs[:40]})", make_snippet(content or f"Tool calls: {tcs}"), ts, ts_iso, title))
            elif any(k in tcs for k in ("edit", "write", "patch", "generate")):
                consec_tool_reads = 0

        elif role == "tool":
            if m["is_error"]:
                tool_errors += 1
                consec_tool_errors += 1
                flags.append("tool-error")
                if consec_tool_errors == 3:
                    conv_tags.add("error-loop")
                    hits.append(("agent_tool_error_loops", cid, mid, fam, role, f"3+ consecutive tool errors ({m['tool_name'] or 'tool'})", make_snippet(content), ts, ts_iso, title))
            else:
                consec_tool_errors = 0

        if flags:
            msg_flag_updates.append((json.dumps(flags), mid))

    friction = min(
        100.0,
        round(
            corr_count * 16.0
            + stall_chains * 14.0
            + min(tool_errors, 10) * 3.5
            + min(fluff_count, 8) * 2.5,
            1,
        ),
    )

    if is_human_session and c["user_turns"] >= 1 and c["assistant_turns"] >= 2 and corr_count == 0 and stall_chains == 0 and tool_errors <= 1 and friction < 8.0:
        conv_tags.add("high-leverage")
        first_u = next((m for m in msgs if m["role"] == "user" and len(clean_user_text(m["content"] or "")) >= 25), None)
        if first_u:
            hits.append(("user_high_leverage_prompts", cid, first_u["id"], fam, "user", "Clean 0-friction run", make_snippet(clean_user_text(first_u["content"])), float(first_u["timestamp"] or started_at), first_u["timestamp_iso"] or started_iso, title))

    if 0 <= hour <= 4 and (c["user_turns"] >= 2 or c["assistant_turns"] >= 4):
        conv_tags.add("late-night")
        hits.append(("sustainability_late_night_marathons", cid, msgs[0]["id"] if msgs else 0, fam, "system", f"Started at {hour:02d}:00 (friction {friction})", f"{title} — {c['user_turns']} user turns, {corr_count} corrections, {tool_errors} tool errors.", started_at, started_iso, title))

    metrics = {
        "tool_errors": tool_errors,
        "correction_count": corr_count,
        "fluff_count": fluff_count,
        "stall_chains": stall_chains,
        "friction_score": friction,
    }
    return metrics, sorted(conv_tags), msg_flag_updates, hits, directive_hits


def analyze_conversations(conn, conv_ids: List[str]) -> dict:
    """Targeted friction & flag analysis for a subset of changed conversations (fast incremental path)."""
    if not conv_ids:
        return {"analyzed": 0, "nonzero_friction": 0}
    unique_ids = list(dict.fromkeys(conv_ids))
    placeholders = ",".join("?" for _ in unique_ids)
    convs = conn.execute(
        f"""
        SELECT id, family, channel, title, project, started_at, started_iso, hour_of_day,
               user_turns, assistant_turns, tool_turns
        FROM conversations
        WHERE id IN ({placeholders})
        """,
        unique_ids,
    ).fetchall()

    analyzed = 0
    nonzero = 0
    for c in convs:
        cid = c["id"]
        msgs = conn.execute(
            "SELECT id, seq, role, content, tool_name, tool_calls_summary, timestamp, timestamp_iso, is_error, char_len FROM messages WHERE conversation_id = ? ORDER BY seq ASC",
            (cid,),
        ).fetchall()
        metrics, tags, msg_flag_updates, _hits, _dirs = _score_conversation_messages(c, msgs)
        conn.execute(
            """
            UPDATE conversations
            SET tool_errors=?, correction_count=?, fluff_count=?, stall_chains=?, friction_score=?, tags_json=?
            WHERE id=?
            """,
            (
                metrics["tool_errors"],
                metrics["correction_count"],
                metrics["fluff_count"],
                metrics["stall_chains"],
                metrics["friction_score"],
                json.dumps(tags),
                cid,
            ),
        )
        if msg_flag_updates:
            conn.executemany("UPDATE messages SET flags_json=? WHERE id=?", msg_flag_updates)
        analyzed += 1
        if metrics["friction_score"] > 0:
            nonzero += 1

    conn.commit()
    return {"analyzed": analyzed, "nonzero_friction": nonzero}


def run_analysis(db_path=None) -> dict:
    conn = init_db(db_path=db_path)
    try:
        # Preserve existing user triage statuses & notes
        existing_status = {}
        for r in conn.execute("SELECT id, status, user_note FROM patterns").fetchall():
            existing_status[r["id"]] = (r["status"], r["user_note"])

        # Clear old evidence
        conn.execute("DELETE FROM pattern_evidence")

        p_occ = Counter()
        p_sessions = defaultdict(set)
        p_family = defaultdict(lambda: Counter())
        p_evidence = defaultdict(list)
        directive_counts = Counter()
        daily_projects = defaultdict(set)
        hour_stats = defaultdict(lambda: {"sessions": 0, "friction_sum": 0.0, "corrections": 0})

        def add_hit(pid: str, conv_id: str, msg_id: int, family: str, role: str, phrase: str, snippet: str, ts: float, ts_iso: str, title: str):
            p_occ[pid] += 1
            p_sessions[pid].add(conv_id)
            p_family[pid][family] += 1
            if len(p_evidence[pid]) < 45:
                p_evidence[pid].append((pid, conv_id, msg_id, family, role, phrase[:80], snippet[:320], ts, ts_iso, title[:120]))

        convs = conn.execute(
            "SELECT id, family, channel, title, project, started_at, started_iso, hour_of_day, user_turns, assistant_turns, tool_turns FROM conversations ORDER BY started_at DESC"
        ).fetchall()

        for c in convs:
            cid = c["id"]
            project = c["project"] or "general"
            started_iso = c["started_iso"] or ""
            hour = int(c["hour_of_day"]) if c["hour_of_day"] is not None else -1

            if started_iso and project != "general":
                daily_projects[started_iso[:10]].add(project)

            msgs = conn.execute(
                "SELECT id, seq, role, content, tool_name, tool_calls_summary, timestamp, timestamp_iso, is_error, char_len FROM messages WHERE conversation_id = ? ORDER BY seq ASC",
                (cid,),
            ).fetchall()

            metrics, tags, msg_flag_updates, hits, dir_hits = _score_conversation_messages(c, msgs)
            for h in hits:
                add_hit(*h)
            for dlabel in dir_hits:
                directive_counts[dlabel] += 1

            if 0 <= hour <= 23:
                hour_stats[hour]["sessions"] += 1
                hour_stats[hour]["friction_sum"] += metrics["friction_score"]
                hour_stats[hour]["corrections"] += metrics["correction_count"]

            conn.execute(
                """
                UPDATE conversations
                SET tool_errors=?, correction_count=?, fluff_count=?, stall_chains=?, friction_score=?, tags_json=?
                WHERE id=?
                """,
                (
                    metrics["tool_errors"],
                    metrics["correction_count"],
                    metrics["fluff_count"],
                    metrics["stall_chains"],
                    metrics["friction_score"],
                    json.dumps(tags),
                    cid,
                ),
            )
            if msg_flag_updates:
                conn.executemany("UPDATE messages SET flags_json=? WHERE id=?", msg_flag_updates)

        for day, projs in sorted(daily_projects.items(), reverse=True):
            if len(projs) >= 4:
                plist = ", ".join(sorted(projs)[:8])
                p_occ["sustainability_context_switching"] += 1
                p_sessions["sustainability_context_switching"].add(day)
                p_family["sustainability_context_switching"]["both"] += 1
                if len(p_evidence["sustainability_context_switching"]) < 30:
                    p_evidence["sustainability_context_switching"].append((
                        "sustainability_context_switching", "", 0, "both", "system",
                        f"{len(projs)} projects on {day}",
                        f"Switched across {len(projs)} active projects in one day: {plist}",
                        0.0, f"{day}T00:00:00", f"Daily Context Map — {day}"
                    ))

        now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        total_patterns_active = 0

        for item in PATTERN_CATALOG:
            pid = item["id"]
            occ = int(p_occ[pid])
            sess_cnt = len(p_sessions[pid])
            hc = int(p_family[pid]["hermes"])
            ac = int(p_family[pid]["agy"])

            if item["polarity"] == "strength":
                impact = min(100.0, round(25 + sess_cnt * 1.5, 1))
            else:
                impact = min(100.0, round(min(60, occ * 0.6) + min(40, sess_cnt * 1.4), 1)) if occ > 0 else 0.0

            what_happens = item["what_happens"]
            if pid == "user_repeated_directives" and directive_counts:
                top_d = ", ".join(f"{k} ({v}×)" for k, v in directive_counts.most_common(5))
                what_happens = f"Top repeated standing instructions detected across sessions: {top_d}."

            status, user_note = existing_status.get(pid, ("new", ""))
            conn.execute(
                """
                INSERT OR REPLACE INTO patterns (
                    id, category, polarity, title, subtitle, what_happens, why_it_matters,
                    suggested_shift, rule_template, occurrences, affected_sessions,
                    hermes_count, agy_count, impact_score, status, user_note, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    pid, item["category"], item["polarity"], item["title"], item["subtitle"],
                    what_happens, item["why_it_matters"], item["suggested_shift"], item["rule_template"],
                    occ, sess_cnt, hc, ac, impact, status, user_note, now
                ),
            )
            if p_evidence[pid]:
                conn.executemany(
                    """
                    INSERT INTO pattern_evidence (
                        pattern_id, conversation_id, message_id, family, role,
                        matched_phrase, snippet, timestamp, timestamp_iso, conv_title
                    ) VALUES (?,?,?,?,?,?,?,?,?,?)
                    """,
                    p_evidence[pid],
                )
            if occ > 0:
                total_patterns_active += 1

        conn.execute(
            "UPDATE sync_runs SET patterns_found=? WHERE id=(SELECT MAX(id) FROM sync_runs)",
            (total_patterns_active,),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "patterns_active": total_patterns_active,
        "top_patterns": [
            {"id": p["id"], "occurrences": p_occ[p["id"]], "sessions": len(p_sessions[p["id"]])}
            for p in PATTERN_CATALOG
            if p_occ[p["id"]] > 0
        ],
        "top_directives": directive_counts.most_common(7),
    }


if __name__ == "__main__":
    res = run_analysis()
    print(json.dumps(res, indent=2))

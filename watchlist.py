#!/usr/bin/env python3
"""
Chronicle Vault — Custom Rhetorical Watchlist & N-Gram Recurring Phrase Miner.
Discovers recurring phrases you or your AI agents repeat without needing a pre-written rule,
and evaluates user-defined custom phrase/regex detectors across all 200k+ messages.
"""

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional

from analyzer import RE_AUTO_PROMPT, clean_user_text, make_snippet
from db import get_conn, init_db

DEFAULT_DETECTORS = [
    {
        "name": "Agent Permission-Seeking",
        "role_scope": "assistant",
        "match_type": "regex",
        "query": r"\b(would you like me to|shall i proceed|do you want me to|let me know if you'?d like me to|should i go ahead)\b",
        "polarity": "remove",
        "replacement_hint": "Execute directly when intent is clear; ask only when blocked on an irreversible choice.",
    },
    {
        "name": "Agent Filler Transitions",
        "role_scope": "assistant",
        "match_type": "regex",
        "query": r"\b(let'?s dive in|it'?s worth noting|in summary,|to summarize,|moving forward,|as mentioned earlier)\b",
        "polarity": "remove",
        "replacement_hint": "Drop rhetorical throat-clearing; lead directly with the concrete action or result.",
    },
    {
        "name": "Agent Unverified Speculation",
        "role_scope": "assistant",
        "match_type": "regex",
        "query": r"\b(should work now|probably works|in theory|i assume|presumably|most likely fixed)\b",
        "polarity": "remove",
        "replacement_hint": "Verify directly with a tool check and report the observed output instead of assuming.",
    },
    {
        "name": "Agent Sign-Off Fluff",
        "role_scope": "assistant",
        "match_type": "regex",
        "query": r"\b(let me know if you need anything else|hope this helps|feel free to ask|happy to help|don'?t hesitate to)\b",
        "polarity": "remove",
        "replacement_hint": "End on the final factual line or the single next concrete action.",
    },
    {
        "name": "User Unbounded Scope Signals",
        "role_scope": "user",
        "match_type": "regex",
        "query": r"\b(fix everything|all of them|do it all|make it perfect|every single)\b",
        "polarity": "watch",
        "replacement_hint": "Anchor broad goals to 1–3 concrete deliverables or one tool at a time so agents stay sharp.",
    },
    {
        "name": "User Repetition / Friction Signals",
        "role_scope": "user",
        "match_type": "regex",
        "query": r"\b(still not|already told|why is it still|how many times|same error|still broken)\b",
        "polarity": "watch",
        "replacement_hint": "Convert recurring friction triggers into a 1-line standing rule in MEMORY.md.",
    },
]

STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was", "were",
    "you", "your", "but", "not", "all", "can", "will", "just", "into", "out", "about",
    "what", "when", "where", "which", "who", "how", "there", "their", "they", "them",
    "been", "being", "has", "had", "does", "did", "doing", "done", "also", "then",
    "than", "too", "very", "more", "most", "some", "any", "each", "other", "only",
    "here", "now", "one", "two", "use", "using", "used", "get", "got", "let", "its",
    "our", "his", "her", "she", "him", "see", "saw", "new", "old", "way", "may",
    "http", "https", "localhost", "127", "com", "org", "html", "json", "file", "files",
    "home", "zoth", "nullaitech", "src", "dist", "tmp", "usr", "bin", "var", "const",
    "cache", "scratch", "hermes", "gemini", "antigravity", "brain", "logs", "log",
    "return", "import", "export", "function", "true", "false", "null", "none", "def",
}

RE_TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9'_-]{1,22}")
RE_CODE_BLOCK = re.compile(r"```[\s\S]*?```")


def seed_default_detectors(conn) -> int:
    existing = conn.execute("SELECT COUNT(*) FROM custom_detectors").fetchone()[0]
    if existing > 0:
        return 0
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    for d in DEFAULT_DETECTORS:
        conn.execute(
            """
            INSERT INTO custom_detectors (
                name, role_scope, match_type, query, polarity, replacement_hint,
                enabled, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,1,?,?)
            """,
            (d["name"], d["role_scope"], d["match_type"], d["query"], d["polarity"], d["replacement_hint"], now, now),
        )
    conn.commit()
    return len(DEFAULT_DETECTORS)


def compile_detector(match_type: str, query: str) -> re.Pattern:
    if match_type == "regex":
        return re.compile(query, re.I)
    return re.compile(r"(?i)" + re.escape(query.strip()))


def scan_detectors(conn, detector_id: Optional[int] = None) -> List[dict]:
    seed_default_detectors(conn)
    if detector_id is not None:
        dets = [dict(r) for r in conn.execute("SELECT * FROM custom_detectors WHERE id=?", (detector_id,)).fetchall()]
    else:
        dets = [dict(r) for r in conn.execute("SELECT * FROM custom_detectors WHERE enabled=1").fetchall()]

    if not dets:
        return []

    compiled = []
    for d in dets:
        try:
            pat = compile_detector(d["match_type"], d["query"])
            compiled.append((d, pat))
        except re.error:
            continue

    stats = {
        d["id"]: {"occ": 0, "sessions": set(), "hermes": 0, "agy": 0, "evidence": []}
        for d, _ in compiled
    }

    rows = conn.execute(
        """
        SELECT m.id, m.conversation_id, m.role, m.content, m.timestamp, m.timestamp_iso,
               c.family, c.channel, c.title
        FROM messages m
        JOIN conversations c ON c.id = m.conversation_id
        WHERE m.role IN ('user', 'assistant') AND m.content IS NOT NULL AND length(m.content) > 2
        ORDER BY m.timestamp DESC
        """
    )

    for r in rows:
        role = r["role"]
        fam = r["family"]
        channel = (r["channel"] or "").lower()
        raw = r["content"] or ""

        if role == "user":
            if channel in ("subagent", "oneshot"):
                continue
            text = clean_user_text(raw)
            if not text or RE_AUTO_PROMPT.search(text):
                continue
        else:
            if raw.startswith("[Tool calls:"):
                continue
            text = raw

        for d, pat in compiled:
            scope = d["role_scope"]
            if scope != "both" and scope != role:
                continue
            m = pat.search(text)
            if m:
                st = stats[d["id"]]
                st["occ"] += 1
                st["sessions"].add(r["conversation_id"])
                if fam == "hermes":
                    st["hermes"] += 1
                else:
                    st["agy"] += 1
                if len(st["evidence"]) < 25:
                    st["evidence"].append({
                        "conversation_id": r["conversation_id"],
                        "message_id": r["id"],
                        "family": fam,
                        "role": role,
                        "matched_phrase": m.group(0)[:80],
                        "snippet": make_snippet(text, m, 220),
                        "timestamp_iso": r["timestamp_iso"] or "",
                        "conv_title": (r["title"] or "")[:100],
                    })

    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    results = []
    for d, _ in compiled:
        st = stats[d["id"]]
        conn.execute(
            """
            UPDATE custom_detectors
            SET occurrences=?, affected_sessions=?, hermes_count=?, agy_count=?, evidence_json=?, updated_at=?
            WHERE id=?
            """,
            (
                st["occ"],
                len(st["sessions"]),
                st["hermes"],
                st["agy"],
                json.dumps(st["evidence"]),
                now,
                d["id"],
            ),
        )
        results.append({
            "id": d["id"],
            "name": d["name"],
            "occurrences": st["occ"],
            "affected_sessions": len(st["sessions"]),
        })
    conn.commit()
    return results


def extract_ngrams(text: str, min_n: int = 2, max_n: int = 3) -> List[str]:
    clean = RE_CODE_BLOCK.sub(" ", text)
    tokens = [t.lower() for t in RE_TOKEN.findall(clean)]
    out = []
    n_tok = len(tokens)
    for n in range(min_n, max_n + 1):
        for i in range(n_tok - n + 1):
            gram = tokens[i : i + n]
            # Require at least one non-stopword and avoid all-stopword grams
            content_words = [w for w in gram if w not in STOPWORDS and len(w) >= 3]
            if len(content_words) < max(1, n - 1):
                continue
            if gram[0] in STOPWORDS and gram[-1] in STOPWORDS:
                continue
            out.append(" ".join(gram))
    return out


def mine_recurring_phrases(conn) -> dict:
    buckets = {
        "user_phrase": Counter(),
        "agent_opener": Counter(),
        "agent_closer": Counter(),
    }
    sess_map = {k: defaultdict(set) for k in buckets}
    fam_map = {k: defaultdict(lambda: Counter()) for k in buckets}
    sample_map: Dict[str, Dict[str, tuple]] = {k: {} for k in buckets}

    rows = conn.execute(
        """
        SELECT m.conversation_id, m.role, m.content, c.family, c.channel
        FROM messages m
        JOIN conversations c ON c.id = m.conversation_id
        WHERE m.role IN ('user', 'assistant') AND m.content IS NOT NULL AND length(m.content) > 12
        ORDER BY m.timestamp DESC
        """
    )

    for r in rows:
        role = r["role"]
        fam = r["family"]
        cid = r["conversation_id"]
        channel = (r["channel"] or "").lower()
        raw = r["content"] or ""

        if role == "user":
            if channel in ("subagent", "oneshot"):
                continue
            text = clean_user_text(raw)
            if not text or RE_AUTO_PROMPT.search(text) or len(text) > 4000:
                continue
            grams = set(extract_ngrams(text, 2, 3))
            for g in grams:
                buckets["user_phrase"][g] += 1
                sess_map["user_phrase"][g].add(cid)
                fam_map["user_phrase"][g][fam] += 1
                if g not in sample_map["user_phrase"]:
                    sample_map["user_phrase"][g] = (make_snippet(text, None, 180), cid)
        else:
            if raw.startswith("[Tool calls:") or len(raw) < 25:
                continue
            opener = raw[:140]
            for g in set(extract_ngrams(opener, 2, 3)):
                buckets["agent_opener"][g] += 1
                sess_map["agent_opener"][g].add(cid)
                fam_map["agent_opener"][g][fam] += 1
                if g not in sample_map["agent_opener"]:
                    sample_map["agent_opener"][g] = (make_snippet(opener, None, 160), cid)

            if len(raw) > 120:
                closer = raw[-160:]
                for g in set(extract_ngrams(closer, 2, 3)):
                    buckets["agent_closer"][g] += 1
                    sess_map["agent_closer"][g].add(cid)
                    fam_map["agent_closer"][g][fam] += 1
                    if g not in sample_map["agent_closer"]:
                        sample_map["agent_closer"][g] = (make_snippet(closer, None, 160), cid)

    conn.execute("DELETE FROM phrase_stats")
    summary = {}
    for bname, counter in buckets.items():
        # Filter to phrases appearing in at least 3 distinct sessions
        ranked = [
            (phrase, cnt)
            for phrase, cnt in counter.most_common(120)
            if len(sess_map[bname][phrase]) >= 3
        ][:25]
        batch = []
        for phrase, cnt in ranked:
            snip, scid = sample_map[bname].get(phrase, ("", ""))
            batch.append((
                bname,
                phrase,
                cnt,
                len(sess_map[bname][phrase]),
                int(fam_map[bname][phrase]["hermes"]),
                int(fam_map[bname][phrase]["agy"]),
                snip,
                scid,
            ))
        conn.executemany(
            """
            INSERT INTO phrase_stats (bucket, phrase, count, sessions, hermes_count, agy_count, sample_snippet, sample_conv_id)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            batch,
        )
        summary[bname] = len(batch)

    conn.commit()
    return summary


def run_watchlist_and_phrases() -> dict:
    conn = init_db()
    dets = scan_detectors(conn)
    phrases = mine_recurring_phrases(conn)
    conn.close()
    return {"detectors": dets, "phrases": phrases}


if __name__ == "__main__":
    print(json.dumps(run_watchlist_and_phrases(), indent=2))

#!/usr/bin/env python3
"""
Chronicle Vault (zoth-memory-vault) — HTTP API & Static Workstation Server.
Default bind: 127.0.0.1:8161 (loopback-only for personal memory privacy).
"""

import json
import mimetypes
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from analytics import compute_model_matrix
from analyzer import run_analysis
from categorizer import ensure_taxonomy_columns, get_taxonomy_summary, run_categorization
from continuity import (
    detect_live_sessions,
    mine_continuity_items,
    preflight_prompt,
    recall_context,
    resolve_continuity_items,
)
from db import DB_PATH, SyncLockError, acquire_sync_lock, get_conn, init_db, redact_secrets, resolve_db_path
from digest import compute_digest, seed_recommended_rules
from hermes_hook import read_systemd_timer_status
from ingest import run_full_ingest
from memory_sync import apply_target_safely, list_backups, preview_target_diff, rollback_backup
from playbook import build_playbook, export_playbook_markdown
from watchlist import run_watchlist_and_phrases, scan_detectors, seed_default_detectors

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DEFAULT_PORT = int(os.environ.get("MEMORY_VAULT_PORT", "8161"))

SYNC_LOCK = threading.Lock()
SYNC_STATE = {"running": False, "last_result": None, "last_error": None}
_TIMER_CACHE = {"ts": 0.0, "val": None}
_RE_LOOPBACK_HOST = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$", re.I)
_RE_LOOPBACK_ORIGIN = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$", re.I)


class _BadBody(Exception):
    """Raised by read_json_body with an HTTP status the handler must send."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _to_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_cached_timer_status(ttl_sec: float = 5.0) -> dict:
    now = time.monotonic()
    if _TIMER_CACHE["val"] is not None and (now - _TIMER_CACHE["ts"]) < ttl_sec:
        return _TIMER_CACHE["val"]
    val = read_systemd_timer_status(timeout=1.0)
    _TIMER_CACHE["ts"] = now
    _TIMER_CACHE["val"] = val
    return val


def row_to_dict(row):
    return dict(row) if row is not None else None


def build_rules_markdown(rules_rows) -> str:
    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    lines = [
        "# Chronicle Vault — Curated Workflow Rules & Agent Hygiene",
        f"_Generated {now} from consolidated Hermes + AGY conversation history._",
        "",
    ]
    by_target = {}
    for r in rules_rows:
        if not r["enabled"]:
            continue
        by_target.setdefault(r["target_file"] or "MEMORY.md", []).append(r)

    if not by_target:
        lines.append("_No active rules yet. Promote patterns from Pattern Radar or add custom rules in the Rules & Hygiene workbench._")
        return "\n".join(lines)

    for target, items in by_target.items():
        lines.append(f"## Target: `{target}`")
        lines.append("")
        for it in items:
            lines.append(f"### {it['title']} ({it['scope']})")
            if it["remove_phrase"]:
                lines.append(f"- **Remove / Stop**: `{it['remove_phrase']}`")
            if it["replace_with"]:
                lines.append(f"- **Shift / Do Instead**: {it['replace_with']}")
            lines.append("")
            lines.append(it["directive"].strip())
            lines.append("")
    return "\n".join(lines).strip() + "\n"


class VaultHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Quiet clean access logging
        pass

    def _send_loopback_cors(self):
        origin = self.headers.get("Origin", "")
        if origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:") or origin in ("http://127.0.0.1", "http://localhost"):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")

    def _check_loopback_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return True
        if not _RE_LOOPBACK_HOST.match(host):
            self.send_json({"error": "Forbidden host header (loopback only)"}, 403)
            return False
        return True

    def _check_loopback_origin(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        if not _RE_LOOPBACK_ORIGIN.match(origin):
            self.send_json({"error": "Forbidden cross-origin request (loopback only)"}, 403)
            return False
        return True

    def do_OPTIONS(self):
        if not self._check_loopback_host():
            return
        self.send_response(204)
        self._send_loopback_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._send_loopback_cors()
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text: str, content_type="text/plain; charset=utf-8", status=200, filename=None):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self):
        # Malformed length -> 400 (never a 500 traceback); oversize ->
        # bounded-drain-then-413; non-object JSON -> 400 (callers use .get).
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (ValueError, TypeError):
            raise _BadBody(400, "Invalid Content-Length")
        if length <= 0:
            return {}
        if length > 2_000_000:
            # Bounded drain so a keep-alive connection stays framed; the
            # caller sends the 413 and the connection is then closed.
            remaining = min(length, 2_000_000)
            try:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass
            self.close_connection = True
            raise _BadBody(413, "Request body too large")
        try:
            raw = self.rfile.read(length)
        except OSError:
            raise _BadBody(400, "Unreadable request body")
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise _BadBody(400, "Invalid JSON")
        if not isinstance(data, dict):
            raise _BadBody(400, "JSON payload must be an object")
        return data

    def serve_static(self, req_path: str):
        clean = req_path.split("?", 1)[0].lstrip("/")
        if not clean:
            clean = "index.html"
        target = (PUBLIC_DIR / clean).resolve()
        if not str(target).startswith(str(PUBLIC_DIR.resolve())) or not target.exists() or target.is_dir():
            target = PUBLIC_DIR / "index.html"
        if not target.exists():
            self.send_json({"error": "Frontend not found"}, 404)
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if not ctype:
            ctype = "application/octet-stream"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "frame-ancestors 'self' http://127.0.0.1:3000 http://localhost:3000")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._check_loopback_host():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        def q1(key, default=""):
            vals = qs.get(key)
            return vals[0] if vals else default

        if path == "/health":
            conn = get_conn(readonly=True)
            try:
                c_cnt = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
                m_cnt = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                p_cnt = conn.execute("SELECT COUNT(*) FROM patterns WHERE occurrences > 0").fetchone()[0]
            finally:
                conn.close()
            self.send_json({
                "status": "ok",
                "service": "chronicle-vault",
                "db": resolve_db_path().name,
                "conversations": c_cnt,
                "messages": m_cnt,
                "active_patterns": p_cnt,
                "sync_running": SYNC_STATE["running"],
            })
            return

        if path == "/api/overview":
            conn = get_conn(readonly=True)
            totals = dict(conn.execute(
                """
                SELECT
                    COUNT(*) as conversations,
                    COALESCE(SUM(total_messages), 0) as messages,
                    COALESCE(SUM(user_turns), 0) as user_turns,
                    COALESCE(SUM(assistant_turns), 0) as assistant_turns,
                    COALESCE(SUM(tool_turns), 0) as tool_turns,
                    COALESCE(SUM(correction_count), 0) as corrections,
                    COALESCE(SUM(fluff_count), 0) as fluff,
                    COALESCE(SUM(stall_chains), 0) as stall_chains,
                    COALESCE(SUM(tool_errors), 0) as tool_errors,
                    ROUND(COALESCE(AVG(friction_score), 0), 1) as avg_friction,
                    COALESCE(SUM(has_secrets), 0) as secret_flagged_convs
                FROM conversations
                """
            ).fetchone())

            by_family = [
                dict(r) for r in conn.execute(
                    """
                    SELECT
                        family,
                        COUNT(*) as conversations,
                        COALESCE(SUM(total_messages), 0) as messages,
                        COALESCE(SUM(user_turns), 0) as user_turns,
                        COALESCE(SUM(correction_count), 0) as corrections,
                        COALESCE(SUM(fluff_count), 0) as fluff,
                        COALESCE(SUM(stall_chains), 0) as stall_chains,
                        COALESCE(SUM(tool_errors), 0) as tool_errors,
                        ROUND(COALESCE(AVG(friction_score), 0), 1) as avg_friction
                    FROM conversations
                    GROUP BY family
                    """
                ).fetchall()
            ]

            hourly = [
                dict(r) for r in conn.execute(
                    """
                    SELECT
                        hour_of_day as hour,
                        COUNT(*) as sessions,
                        ROUND(AVG(friction_score), 1) as avg_friction,
                        COALESCE(SUM(correction_count), 0) as corrections
                    FROM conversations
                    WHERE hour_of_day >= 0
                    GROUP BY hour_of_day
                    ORDER BY hour_of_day ASC
                    """
                ).fetchall()
            ]

            top_projects = [
                dict(r) for r in conn.execute(
                    """
                    SELECT
                        project,
                        COUNT(*) as sessions,
                        COALESCE(SUM(total_messages), 0) as messages,
                        ROUND(AVG(friction_score), 1) as avg_friction,
                        COALESCE(SUM(correction_count), 0) as corrections
                    FROM conversations
                    WHERE project != ''
                    GROUP BY project
                    ORDER BY sessions DESC
                    LIMIT 12
                    """
                ).fetchall()
            ]

            top_patterns = [
                dict(r) for r in conn.execute(
                    """
                    SELECT * FROM patterns
                    WHERE occurrences > 0
                    ORDER BY impact_score DESC, occurrences DESC
                    LIMIT 8
                    """
                ).fetchall()
            ]

            rules_count = conn.execute("SELECT COUNT(*) FROM rules WHERE enabled = 1").fetchone()[0]
            last_sync = row_to_dict(conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone())
            taxonomy = get_taxonomy_summary(conn)
            conn.close()

            self.send_json({
                "totals": totals,
                "by_family": by_family,
                "hourly": hourly,
                "top_projects": top_projects,
                "top_patterns": top_patterns,
                "taxonomy": taxonomy,
                "active_rules": rules_count,
                "last_sync": last_sync,
                "sync_timer": get_cached_timer_status(),
                "sync_running": SYNC_STATE["running"],
            })
            return

        if path == "/api/patterns":
            category = q1("category")
            polarity = q1("polarity")
            status = q1("status")
            where = ["1=1"]
            params = []
            if category and category != "all":
                where.append("category = ?")
                params.append(category)
            if polarity and polarity != "all":
                where.append("polarity = ?")
                params.append(polarity)
            if status and status != "all":
                where.append("status = ?")
                params.append(status)

            conn = get_conn(readonly=True)
            rows = [
                dict(r) for r in conn.execute(
                    f"SELECT * FROM patterns WHERE {' AND '.join(where)} ORDER BY impact_score DESC, occurrences DESC",
                    params,
                ).fetchall()
            ]
            conn.close()
            self.send_json({"patterns": rows})
            return

        if path.startswith("/api/patterns/"):
            pid = urllib.parse.unquote(path[len("/api/patterns/"):]).strip("/")
            redact = q1("redact", "1") != "0"
            conn = get_conn(readonly=True)
            pat = row_to_dict(conn.execute("SELECT * FROM patterns WHERE id = ?", (pid,)).fetchone())
            if not pat:
                conn.close()
                self.send_json({"error": "Pattern not found"}, 404)
                return
            ev = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM pattern_evidence WHERE pattern_id = ? ORDER BY timestamp DESC LIMIT 45",
                    (pid,),
                ).fetchall()
            ]
            if redact:
                for item in ev:
                    item["snippet"] = redact_secrets(item["snippet"])
            conn.close()
            self.send_json({"pattern": pat, "evidence": ev})
            return

        if path == "/api/conversations":
            family = q1("family", "all")
            profile = q1("profile", "all")
            project = q1("project", "all")
            category = q1("category", "all")
            outcome = q1("outcome", "all")
            tag = q1("tag", "all")
            q = q1("q", "").strip()
            sort = q1("sort", "recent")
            limit = min(100, max(5, int(q1("limit", "40") or 40)))
            offset = max(0, int(q1("offset", "0") or 0))
            redact = q1("redact", "1") != "0"

            conn = get_conn(readonly=True)
            where = ["1=1"]
            params = []
            if family != "all":
                where.append("c.family = ?")
                params.append(family)
            if profile != "all":
                where.append("c.profile = ?")
                params.append(profile)
            if project != "all":
                where.append("c.project = ?")
                params.append(project)
            if category != "all":
                where.append("c.primary_category = ?")
                params.append(category)
            if outcome != "all":
                where.append("c.outcome_status = ?")
                params.append(outcome)
            if tag != "all":
                where.append("c.tags_json LIKE ?")
                params.append(f'%"{tag}"%')

            order_map = {
                "recent": "c.started_at DESC",
                "friction": "c.friction_score DESC, c.started_at DESC",
                "messages": "c.total_messages DESC, c.started_at DESC",
                "corrections": "c.correction_count DESC, c.started_at DESC",
            }
            order_sql = order_map.get(sort, "c.started_at DESC")

            if q:
                # Safe FTS5 query
                safe_q = '"' + q.replace('"', '""') + '"'
                sql = f"""
                    SELECT DISTINCT c.*
                    FROM conversations c
                    JOIN messages_fts f ON f.conversation_id = c.id
                    WHERE messages_fts MATCH ? AND {' AND '.join(where)}
                    ORDER BY {order_sql}
                    LIMIT ? OFFSET ?
                """
                count_sql = f"""
                    SELECT COUNT(DISTINCT c.id)
                    FROM conversations c
                    JOIN messages_fts f ON f.conversation_id = c.id
                    WHERE messages_fts MATCH ? AND {' AND '.join(where)}
                """
                try:
                    total = conn.execute(count_sql, [safe_q] + params).fetchone()[0]
                    rows = [dict(r) for r in conn.execute(sql, [safe_q] + params + [limit, offset]).fetchall()]
                except Exception:
                    # Fallback LIKE search
                    like_q = f"%{q}%"
                    rows = [
                        dict(r) for r in conn.execute(
                            f"SELECT c.* FROM conversations c WHERE (c.title LIKE ? OR c.preview LIKE ?) AND {' AND '.join(where)} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                            [like_q, like_q] + params + [limit, offset],
                        ).fetchall()
                    ]
                    total = len(rows)
            else:
                total = conn.execute(f"SELECT COUNT(*) FROM conversations c WHERE {' AND '.join(where)}", params).fetchone()[0]
                rows = [
                    dict(r) for r in conn.execute(
                        f"SELECT c.* FROM conversations c WHERE {' AND '.join(where)} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                        params + [limit, offset],
                    ).fetchall()
                ]

            if redact:
                for r in rows:
                    r["title"] = redact_secrets(r["title"])
                    r["preview"] = redact_secrets(r["preview"])

            # Distinct filters metadata
            projects = [r[0] for r in conn.execute("SELECT DISTINCT project FROM conversations WHERE project != '' ORDER BY project").fetchall()]
            profiles = [r[0] for r in conn.execute("SELECT DISTINCT profile FROM conversations WHERE profile != '' ORDER BY profile").fetchall()]
            categories = [r[0] for r in conn.execute("SELECT DISTINCT primary_category FROM conversations WHERE primary_category != '' ORDER BY primary_category").fetchall()]
            outcomes = [r[0] for r in conn.execute("SELECT DISTINCT outcome_status FROM conversations WHERE outcome_status != '' ORDER BY outcome_status").fetchall()]
            conn.close()

            self.send_json({
                "total": total,
                "limit": limit,
                "offset": offset,
                "conversations": rows,
                "filters": {"projects": projects[:50], "profiles": profiles, "categories": categories, "outcomes": outcomes},
            })
            return

        if path.startswith("/api/conversations/"):
            cid = urllib.parse.unquote(path[len("/api/conversations/"):]).strip("/")
            redact = q1("redact", "1") != "0"
            include_tools = q1("tools", "0") == "1"
            conn = get_conn(readonly=True)
            conv = row_to_dict(conn.execute("SELECT * FROM conversations WHERE id = ?", (cid,)).fetchone())
            if not conv:
                conn.close()
                self.send_json({"error": "Conversation not found"}, 404)
                return

            if include_tools:
                msgs = [dict(r) for r in conn.execute("SELECT * FROM messages WHERE conversation_id = ? ORDER BY seq ASC LIMIT 600", (cid,)).fetchall()]
            else:
                msgs = [dict(r) for r in conn.execute("SELECT * FROM messages WHERE conversation_id = ? AND role IN ('user','assistant') ORDER BY seq ASC LIMIT 500", (cid,)).fetchall()]

            anns = [dict(r) for r in conn.execute("SELECT * FROM annotations WHERE conversation_id = ? ORDER BY id DESC", (cid,)).fetchall()]
            if redact:
                conv["title"] = redact_secrets(conv["title"])
                conv["preview"] = redact_secrets(conv["preview"])
                for m in msgs:
                    m["content"] = redact_secrets(m["content"])

            conn.close()
            self.send_json({"conversation": conv, "messages": msgs, "annotations": anns})
            return

        if path == "/api/rules/seed-recommended":
            body = json.dumps({"error": "Method not allowed. Use POST /api/rules/seed-recommended."}).encode("utf-8")
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self._send_loopback_cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/rules":
            conn = get_conn(readonly=True)
            rows = [dict(r) for r in conn.execute("SELECT * FROM rules ORDER BY enabled DESC, id DESC").fetchall()]
            conn.close()
            self.send_json({"rules": rows})
            return

        if path == "/api/export/rules":
            fmt = q1("format", "markdown")
            conn = get_conn(readonly=True)
            rows = [dict(r) for r in conn.execute("SELECT * FROM rules ORDER BY target_file, id").fetchall()]
            conn.close()
            if fmt == "json":
                self.send_json({"rules": rows})
            else:
                md = build_rules_markdown(rows)
                self.send_text(md, "text/markdown; charset=utf-8", filename="WORKFLOW_RULES.md")
            return

        if path == "/api/sources":
            conn = get_conn(readonly=True)
            sources = [dict(r) for r in conn.execute("SELECT * FROM sources ORDER BY family, id").fetchall()]
            snaps = [dict(r) for r in conn.execute("SELECT * FROM memory_snapshots ORDER BY id").fetchall()]
            runs = [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 10").fetchall()]
            conn.close()
            self.send_json({
                "sources": sources,
                "memory_snapshots": snaps,
                "sync_runs": runs,
                "sync_running": SYNC_STATE["running"],
            })
            return

        if path == "/api/detectors":
            redact = q1("redact", "1") != "0"
            conn = get_conn(readonly=True)
            rows = [dict(r) for r in conn.execute("SELECT * FROM custom_detectors ORDER BY occurrences DESC, id DESC").fetchall()]
            conn.close()
            for r in rows:
                try:
                    ev = json.loads(r.get("evidence_json") or "[]")
                except Exception:
                    ev = []
                if redact:
                    for item in ev:
                        item["snippet"] = redact_secrets(item.get("snippet", ""))
                r["evidence"] = ev
                r.pop("evidence_json", None)
            self.send_json({"detectors": rows})
            return

        if path == "/api/phrases":
            bucket = q1("bucket", "all")
            redact = q1("redact", "1") != "0"
            conn = get_conn(readonly=True)
            if bucket and bucket != "all":
                rows = [dict(r) for r in conn.execute("SELECT * FROM phrase_stats WHERE bucket=? ORDER BY count DESC LIMIT 30", (bucket,)).fetchall()]
            else:
                rows = [dict(r) for r in conn.execute("SELECT * FROM phrase_stats ORDER BY bucket, count DESC").fetchall()]
            conn.close()
            if redact:
                for r in rows:
                    r["sample_snippet"] = redact_secrets(r.get("sample_snippet", ""))
            self.send_json({"phrases": rows})
            return

        if path == "/api/memory-sync/preview":
            target = q1("target", "MEMORY.md")
            conn = get_conn(readonly=True)
            res = preview_target_diff(conn, target)
            conn.close()
            self.send_json(res, 400 if "error" in res else 200)
            return

        if path == "/api/memory-sync/backups":
            self.send_json({"backups": list_backups()})
            return

        if path == "/api/digest":
            fmt = q1("format", "json")
            conn = get_conn(readonly=True)
            res = compute_digest(conn)
            conn.close()
            if fmt == "markdown":
                self.send_text(res["markdown"], "text/markdown; charset=utf-8", filename="WORKFLOW_DIGEST.md")
            else:
                self.send_json(res)
            return

        if path == "/api/continuity/overview":
            item_type = q1("type", "all")
            status = q1("status", "open")
            redact = q1("redact", "1") != "0"
            conn = get_conn(readonly=True)
            where = ["1=1"]
            params = []
            if item_type != "all":
                where.append("item_type = ?")
                params.append(item_type)
            if status != "all":
                where.append("status = ?")
                params.append(status)
            items = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM continuity_items WHERE {' AND '.join(where)} ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, timestamp DESC LIMIT 80",
                    params,
                ).fetchall()
            ]
            counts = {
                "unfinished_open": conn.execute("SELECT COUNT(*) FROM continuity_items WHERE item_type='unfinished' AND status='open'").fetchone()[0],
                "innovation_open": conn.execute("SELECT COUNT(*) FROM continuity_items WHERE item_type='innovation' AND status='open'").fetchone()[0],
                "resolved": conn.execute("SELECT COUNT(*) FROM continuity_items WHERE status IN ('resolved','promoted')").fetchone()[0],
            }
            conn.close()
            if redact:
                for it in items:
                    it["title"] = redact_secrets(it["title"])
                    it["snippet"] = redact_secrets(it["snippet"])
            self.send_json({"counts": counts, "items": items})
            return

        if path == "/api/continuity/recall":
            q = q1("q", "").strip()
            project = q1("project", "").strip()
            redact = q1("redact", "1") != "0"
            conn = get_conn(readonly=True)
            res = recall_context(conn, q, project=project, redact=redact)
            conn.close()
            self.send_json(res)
            return

        if path == "/api/continuity/live":
            redact = q1("redact", "1") != "0"
            conn = get_conn(readonly=True)
            res = detect_live_sessions(conn, redact=redact)
            conn.close()
            self.send_json(res)
            return

        if path == "/api/playbook":
            fmt = q1("format", "json")
            redact = q1("redact", "1") != "0"
            conn = get_conn(readonly=True)
            if fmt == "markdown":
                md = export_playbook_markdown(conn, redact=redact)
                conn.close()
                self.send_text(md, "text/markdown; charset=utf-8", filename="PERSONAL_PLAYBOOK.md")
            else:
                res = build_playbook(conn, redact=redact)
                conn.close()
                self.send_json(res)
            return

        if path == "/api/analytics/models":
            conn = get_conn(readonly=True)
            res = compute_model_matrix(conn)
            conn.close()
            self.send_json(res)
            return

        # Serve static frontend
        self.serve_static(path)

    def do_POST(self):
        if not self._check_loopback_host() or not self._check_loopback_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self.read_json_body()
        except _BadBody as e:
            self.send_json({"error": e.message}, e.status)
            return

        if path == "/api/sync":
            if SYNC_STATE["running"]:
                self.send_json({"status": "already_running"})
                return

            def _worker():
                with SYNC_LOCK:
                    SYNC_STATE["running"] = True
                    SYNC_STATE["last_error"] = None
                    try:
                        with acquire_sync_lock(timeout=0.0):
                            ing = run_full_ingest()
                            ana = run_analysis()
                            cat = run_categorization()
                            wl = run_watchlist_and_phrases()
                            cont = mine_continuity_items()
                            SYNC_STATE["last_result"] = {"ingest": ing, "analysis": ana, "taxonomy": cat, "watchlist": wl, "continuity": cont}
                    except SyncLockError as e:
                        SYNC_STATE["last_error"] = str(e)
                    except Exception as e:
                        SYNC_STATE["last_error"] = str(e)
                    finally:
                        SYNC_STATE["running"] = False

            threading.Thread(target=_worker, daemon=True).start()
            self.send_json({"status": "started"})
            return

        if path.startswith("/api/patterns/") and path.endswith("/promote"):
            pid = urllib.parse.unquote(path[len("/api/patterns/"):-len("/promote")]).strip("/")
            target_file = str(body.get("target_file") or "MEMORY.md")
            conn = get_conn(readonly=False)
            pat = row_to_dict(conn.execute("SELECT * FROM patterns WHERE id = ?", (pid,)).fetchone())
            if not pat:
                conn.close()
                self.send_json({"error": "Pattern not found"}, 404)
                return
            now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            conn.execute("UPDATE patterns SET status='promoted', updated_at=? WHERE id=?", (now, pid))
            cur = conn.execute(
                """
                INSERT INTO rules (pattern_id, scope, target_file, title, directive, remove_phrase, replace_with, enabled, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,1,?,?)
                """,
                (
                    pid,
                    pat["category"],
                    target_file,
                    pat["title"],
                    pat["rule_template"],
                    pat["subtitle"] if pat["polarity"] == "remove" else "",
                    pat["suggested_shift"],
                    now,
                    now,
                ),
            )
            rule_id = cur.lastrowid
            conn.commit()
            rule = row_to_dict(conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone())
            conn.close()
            self.send_json({"status": "promoted", "rule": rule})
            return

        if path == "/api/rules/seed-recommended":
            conn = get_conn(readonly=False)
            try:
                res = seed_recommended_rules(conn)
            finally:
                conn.close()
            self.send_json(res)
            return

        if path == "/api/rules":
            title = str(body.get("title") or "").strip()
            directive = str(body.get("directive") or "").strip()
            if not title or not directive:
                self.send_json({"error": "title and directive are required"}, 400)
                return
            now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            conn = get_conn(readonly=False)
            cur = conn.execute(
                """
                INSERT INTO rules (pattern_id, scope, target_file, title, directive, remove_phrase, replace_with, enabled, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,1,?,?)
                """,
                (
                    str(body.get("pattern_id") or ""),
                    str(body.get("scope") or "both"),
                    str(body.get("target_file") or "MEMORY.md"),
                    title,
                    directive,
                    str(body.get("remove_phrase") or ""),
                    str(body.get("replace_with") or ""),
                    now,
                    now,
                ),
            )
            rid = cur.lastrowid
            conn.commit()
            rule = row_to_dict(conn.execute("SELECT * FROM rules WHERE id = ?", (rid,)).fetchone())
            conn.close()
            self.send_json({"rule": rule}, 201)
            return

        if path.startswith("/api/conversations/") and path.endswith("/annotations"):
            cid = urllib.parse.unquote(path[len("/api/conversations/"):-len("/annotations")]).strip("/")
            note = str(body.get("note") or "").strip()
            if not note:
                self.send_json({"error": "note is required"}, 400)
                return
            label = str(body.get("label") or "reflection")
            msg_id = body.get("message_id")
            now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            conn = get_conn(readonly=False)
            cur = conn.execute(
                "INSERT INTO annotations (conversation_id, message_id, label, note, created_at) VALUES (?,?,?,?,?)",
                (cid, msg_id, label, note, now),
            )
            aid = cur.lastrowid
            conn.commit()
            ann = row_to_dict(conn.execute("SELECT * FROM annotations WHERE id = ?", (aid,)).fetchone())
            conn.close()
            self.send_json({"annotation": ann}, 201)
            return

        if path == "/api/detectors":
            name = str(body.get("name") or "").strip()
            query = str(body.get("query") or "").strip()
            if not name or not query:
                self.send_json({"error": "name and query are required"}, 400)
                return
            match_type = str(body.get("match_type") or "phrase")
            if match_type not in ("phrase", "regex"):
                match_type = "phrase"
            role_scope = str(body.get("role_scope") or "both")
            if role_scope not in ("user", "assistant", "both"):
                role_scope = "both"
            polarity = str(body.get("polarity") or "remove")
            hint = str(body.get("replacement_hint") or "").strip()
            now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            conn = get_conn(readonly=False)
            cur = conn.execute(
                """
                INSERT INTO custom_detectors (name, role_scope, match_type, query, polarity, replacement_hint, enabled, created_at, updated_at)
                VALUES (?,?,?,?,?,?,1,?,?)
                """,
                (name, role_scope, match_type, query, polarity, hint, now, now),
            )
            did = cur.lastrowid
            conn.commit()
            scan_detectors(conn, detector_id=did)
            det = row_to_dict(conn.execute("SELECT * FROM custom_detectors WHERE id=?", (did,)).fetchone())
            conn.close()
            self.send_json({"detector": det}, 201)
            return

        if path.startswith("/api/detectors/") and path.endswith("/promote"):
            did = path[len("/api/detectors/"):-len("/promote")].strip("/")
            target_file = str(body.get("target_file") or "MEMORY.md")
            conn = get_conn(readonly=False)
            det = row_to_dict(conn.execute("SELECT * FROM custom_detectors WHERE id=?", (did,)).fetchone())
            if not det:
                conn.close()
                self.send_json({"error": "Detector not found"}, 404)
                return
            now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            directive = det["replacement_hint"] or f"Eliminate or refactor recurring pattern: {det['query']}"
            cur = conn.execute(
                """
                INSERT INTO rules (pattern_id, scope, target_file, title, directive, remove_phrase, replace_with, enabled, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,1,?,?)
                """,
                (
                    f"detector:{did}",
                    "rhetoric" if det["role_scope"] == "assistant" else det["role_scope"],
                    target_file,
                    det["name"],
                    directive,
                    det["query"],
                    det["replacement_hint"],
                    now,
                    now,
                ),
            )
            rid = cur.lastrowid
            conn.commit()
            rule = row_to_dict(conn.execute("SELECT * FROM rules WHERE id=?", (rid,)).fetchone())
            conn.close()
            self.send_json({"status": "promoted", "rule": rule})
            return

        if path == "/api/memory-sync/apply":
            target = str(body.get("target_file") or "MEMORY.md")
            conn = get_conn(readonly=False)
            res = apply_target_safely(conn, target)
            conn.close()
            self.send_json(res, 400 if "error" in res else 200)
            return

        if path == "/api/continuity/recall":
            q = str(body.get("query") or body.get("q") or "").strip()
            project = str(body.get("project") or "").strip()
            redact = bool(body.get("redact", True))
            conn = get_conn(readonly=True)
            res = recall_context(conn, q, project=project, redact=redact)
            conn.close()
            self.send_json(res)
            return

        if path == "/api/continuity/preflight":
            draft = str(body.get("draft") or body.get("query") or "").strip()
            redact = bool(body.get("redact", True))
            conn = get_conn(readonly=True)
            res = preflight_prompt(conn, draft, redact=redact)
            conn.close()
            self.send_json(res)
            return

        if path == "/api/continuity/resolve":
            target = str(
                body.get("id")
                or body.get("item_id")
                or body.get("conversation_id")
                or body.get("query")
                or body.get("target")
                or ""
            ).strip()
            status = str(body.get("status") or "resolved").strip().lower()
            item_type = str(body.get("item_type") or body.get("type") or "all").strip().lower()
            limit = _to_int(body.get("limit"), 20)
            conn = get_conn(readonly=False)
            res = resolve_continuity_items(conn, target, status=status, item_type=item_type, limit=limit)
            conn.close()
            if res.get("error"):
                self.send_json(res, 400)
            elif res["updated"] == 0:
                self.send_json({"error": "No matching continuity item found", **res}, 404)
            else:
                self.send_json(res)
            return

        if path == "/api/memory-sync/rollback":
            bname = str(body.get("backup") or "").strip()
            res = rollback_backup(bname)
            self.send_json(res, 400 if "error" in res else 200)
            return

        self.send_json({"error": "Not found"}, 404)

    def do_PATCH(self):
        if not self._check_loopback_host() or not self._check_loopback_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self.read_json_body()
        except _BadBody as e:
            self.send_json({"error": e.message}, e.status)
            return

        if path.startswith("/api/patterns/"):
            pid = urllib.parse.unquote(path[len("/api/patterns/"):]).strip("/")
            status = body.get("status")
            user_note = body.get("user_note")
            now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            conn = get_conn(readonly=False)
            if status is not None and user_note is not None:
                conn.execute("UPDATE patterns SET status=?, user_note=?, updated_at=? WHERE id=?", (status, user_note, now, pid))
            elif status is not None:
                conn.execute("UPDATE patterns SET status=?, updated_at=? WHERE id=?", (status, now, pid))
            elif user_note is not None:
                conn.execute("UPDATE patterns SET user_note=?, updated_at=? WHERE id=?", (user_note, now, pid))
            conn.commit()
            pat = row_to_dict(conn.execute("SELECT * FROM patterns WHERE id = ?", (pid,)).fetchone())
            conn.close()
            self.send_json({"pattern": pat})
            return

        if path.startswith("/api/continuity/items/"):
            iid = path[len("/api/continuity/items/"):].strip("/")
            status = str(body.get("status") or "resolved").strip().lower()
            conn = get_conn(readonly=False)
            conn.execute("UPDATE continuity_items SET status=? WHERE id=?", (status, iid))
            conn.commit()
            updated = row_to_dict(conn.execute("SELECT * FROM continuity_items WHERE id=?", (iid,)).fetchone())
            conn.close()
            self.send_json({"item": updated})
            return

        if path.startswith("/api/rules/"):
            rid = path[len("/api/rules/"):].strip("/")
            now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            conn = get_conn(readonly=False)
            cur_row = row_to_dict(conn.execute("SELECT * FROM rules WHERE id = ?", (rid,)).fetchone())
            if not cur_row:
                conn.close()
                self.send_json({"error": "Rule not found"}, 404)
                return
            conn.execute(
                """
                UPDATE rules
                SET title=?, directive=?, scope=?, target_file=?, remove_phrase=?, replace_with=?, enabled=?, updated_at=?
                WHERE id=?
                """,
                (
                    body.get("title", cur_row["title"]),
                    body.get("directive", cur_row["directive"]),
                    body.get("scope", cur_row["scope"]),
                    body.get("target_file", cur_row["target_file"]),
                    body.get("remove_phrase", cur_row["remove_phrase"]),
                    body.get("replace_with", cur_row["replace_with"]),
                    _to_int(body.get("enabled", cur_row["enabled"]), cur_row["enabled"]),
                    now,
                    rid,
                ),
            )
            conn.commit()
            updated = row_to_dict(conn.execute("SELECT * FROM rules WHERE id = ?", (rid,)).fetchone())
            conn.close()
            self.send_json({"rule": updated})
            return

        self.send_json({"error": "Not found"}, 404)

    def do_DELETE(self):
        if not self._check_loopback_host() or not self._check_loopback_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/continuity/items/"):
            iid = path[len("/api/continuity/items/"):].strip("/")
            conn = get_conn(readonly=False)
            conn.execute("UPDATE continuity_items SET status='dismissed' WHERE id=?", (iid,))
            conn.commit()
            updated = row_to_dict(conn.execute("SELECT * FROM continuity_items WHERE id=?", (iid,)).fetchone())
            conn.close()
            self.send_json({"item": updated})
            return

        if path.startswith("/api/rules/"):
            rid = path[len("/api/rules/"):].strip("/")
            conn = get_conn(readonly=False)
            conn.execute("DELETE FROM rules WHERE id = ?", (rid,))
            conn.commit()
            conn.close()
            self.send_json({"deleted": True, "id": rid})
            return

        if path.startswith("/api/detectors/"):
            did = path[len("/api/detectors/"):].strip("/")
            conn = get_conn(readonly=False)
            conn.execute("DELETE FROM custom_detectors WHERE id = ?", (did,))
            conn.commit()
            conn.close()
            self.send_json({"deleted": True, "id": did})
            return

        self.send_json({"error": "Not found"}, 404)


def run_server(port: int = DEFAULT_PORT, host: str = "127.0.0.1"):
    init_db().close()
    httpd = ThreadingHTTPServer((host, port), VaultHandler)
    print(f"Chronicle Vault listening on http://{host}:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Run Chronicle Vault server")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--host", type=str, default="127.0.0.1")
    args = ap.parse_args()
    run_server(port=args.port, host=args.host)

#!/usr/bin/env python3
"""
Chronicle Vault — Zero-Dependency JSON-RPC 2.0 MCP Server (stdio).
Exposes read-only memory recall, prompt preflight, FTS5 search, pattern intelligence,
and unfinished/parked continuity items from data/memory_vault.db.
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from continuity import preflight_prompt, recall_context
from db import DB_PATH, get_conn, redact_secrets

SERVER_INFO = {
    "name": "chronicle-vault",
    "version": "1.0.0",
}
PROTOCOL_VERSION = "2024-11-05"

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "chronicle_recall",
        "description": (
            "Auto-connect a topic, prompt, or repo to related past Hermes + AGY conversations, "
            "repetition alerts, unfinished breakage warnings, and parked innovation ideas. "
            "Returns both an injectable Markdown brief and structured JSON."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Topic, prompt, error message, or entity to recall context for.",
                },
                "project": {
                    "type": "string",
                    "description": "Optional project/repo slug (e.g. 'zoth-studio-v2', 'zoth-memory-vault').",
                    "default": "",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "chronicle_preflight",
        "description": (
            "Lint a draft prompt before execution: scores clarity/scope (0-100), flags multi-ask stacking "
            "or missing verification gates, attaches breakage warnings from history, and returns a tightened prompt."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "draft": {
                    "type": "string",
                    "description": "Draft prompt text to lint before sending.",
                },
            },
            "required": ["draft"],
        },
    },
    {
        "name": "chronicle_search",
        "description": (
            "Full-text FTS5 search across consolidated Hermes and AGY conversations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query string.",
                },
                "family": {
                    "type": "string",
                    "enum": ["all", "hermes", "agy"],
                    "description": "Filter by agent family: 'all', 'hermes', or 'agy'.",
                    "default": "all",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of matching conversations to return (1-50).",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 50,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "chronicle_patterns",
        "description": (
            "Return top detected workflow, agent, rhetorical, and sustainability patterns "
            "ordered by impact score."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": ["all", "user", "agent", "rhetoric", "sustainability"],
                    "description": "Optional pattern category filter.",
                    "default": "all",
                },
            },
        },
    },
    {
        "name": "chronicle_unfinished",
        "description": (
            "Return open unfinished/fragile work loops and parked innovation ideas from continuity_items."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Optional project/repo slug filter.",
                    "default": "",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of open items to return (1-100).",
                    "default": 15,
                    "minimum": 1,
                    "maximum": 100,
                },
            },
        },
    },
]


def _log(msg: str) -> None:
    sys.stderr.write(f"[chronicle-mcp] {msg}\n")
    sys.stderr.flush()


def _send(payload: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error_response(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _open_ro():
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Chronicle Vault DB not found at {DB_PATH}")
    return get_conn(readonly=True)


def tool_chronicle_recall(args: Dict[str, Any]) -> Dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("'query' is required and must be non-empty")
    project = str(args.get("project") or "").strip()
    conn = _open_ro()
    try:
        res = recall_context(conn, query, project=project, redact=True)
    finally:
        conn.close()
    brief = res.get("injectable_brief", "")
    return {
        "content": [
            {"type": "text", "text": brief},
            {"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)},
        ],
        "structuredContent": res,
        "isError": False,
    }


def tool_chronicle_preflight(args: Dict[str, Any]) -> Dict[str, Any]:
    draft = str(args.get("draft") or "").strip()
    if not draft:
        raise ValueError("'draft' is required and must be non-empty")
    conn = _open_ro()
    try:
        res = preflight_prompt(conn, draft, redact=True)
    finally:
        conn.close()
    return {
        "content": [
            {"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)},
        ],
        "structuredContent": res,
        "isError": False,
    }


def tool_chronicle_search(args: Dict[str, Any]) -> Dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("'query' is required and must be non-empty")
    family = str(args.get("family") or "all").strip().lower()
    if family not in ("all", "hermes", "agy"):
        family = "all"
    try:
        limit = int(args.get("limit", 10))
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, 50))

    safe_q = '"' + query.replace('"', '""') + '"'
    where = "AND c.family = ?" if family != "all" else ""
    params: List[Any] = [safe_q] + ([family] if family != "all" else []) + [limit]

    conn = _open_ro()
    try:
        rows = conn.execute(
            f"""
            SELECT DISTINCT c.id, c.family, c.profile, c.channel, c.title, c.preview,
                   c.project, c.started_iso, c.friction_score, c.total_messages
            FROM conversations c
            JOIN messages_fts f ON f.conversation_id = c.id
            WHERE messages_fts MATCH ? {where}
            ORDER BY c.started_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        results = []
        for r in rows:
            rd = dict(r)
            rd["title"] = redact_secrets(rd.get("title") or "")
            rd["preview"] = redact_secrets(rd.get("preview") or "")
            results.append(rd)
    finally:
        conn.close()

    payload = {
        "query": query,
        "family": family,
        "count": len(results),
        "results": results,
    }
    return {
        "content": [
            {"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)},
        ],
        "structuredContent": payload,
        "isError": False,
    }


def tool_chronicle_patterns(args: Dict[str, Any]) -> Dict[str, Any]:
    category = str(args.get("category") or "all").strip().lower()
    if category not in ("all", "user", "agent", "rhetoric", "sustainability"):
        category = "all"

    conn = _open_ro()
    try:
        if category != "all":
            rows = conn.execute(
                "SELECT * FROM patterns WHERE category = ? AND occurrences > 0 ORDER BY impact_score DESC",
                (category,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM patterns WHERE occurrences > 0 ORDER BY impact_score DESC"
            ).fetchall()
        patterns = [dict(r) for r in rows]
    finally:
        conn.close()

    payload = {
        "category": category,
        "count": len(patterns),
        "patterns": patterns,
    }
    return {
        "content": [
            {"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)},
        ],
        "structuredContent": payload,
        "isError": False,
    }


def tool_chronicle_unfinished(args: Dict[str, Any]) -> Dict[str, Any]:
    project = str(args.get("project") or "").strip()
    try:
        limit = int(args.get("limit", 15))
    except (TypeError, ValueError):
        limit = 15
    limit = max(1, min(limit, 100))

    conn = _open_ro()
    try:
        if project:
            rows = conn.execute(
                """
                SELECT * FROM continuity_items
                WHERE status = 'open' AND project = ?
                ORDER BY
                    CASE item_type WHEN 'unfinished' THEN 0 ELSE 1 END,
                    CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                    timestamp DESC
                LIMIT ?
                """,
                (project, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM continuity_items
                WHERE status = 'open'
                ORDER BY
                    CASE item_type WHEN 'unfinished' THEN 0 ELSE 1 END,
                    CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                    timestamp DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        items = []
        for r in rows:
            it = dict(r)
            it["title"] = redact_secrets(it.get("title") or "")
            it["snippet"] = redact_secrets(it.get("snippet") or "")
            try:
                it["entities"] = json.loads(it.get("entities_json") or "[]")
            except Exception:
                it["entities"] = []
            items.append(it)
    finally:
        conn.close()

    payload = {
        "project": project or "all",
        "count": len(items),
        "unfinished_count": sum(1 for x in items if x["item_type"] == "unfinished"),
        "innovation_count": sum(1 for x in items if x["item_type"] == "innovation"),
        "items": items,
    }
    return {
        "content": [
            {"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)},
        ],
        "structuredContent": payload,
        "isError": False,
    }


TOOL_HANDLERS = {
    "chronicle_recall": tool_chronicle_recall,
    "chronicle_preflight": tool_chronicle_preflight,
    "chronicle_search": tool_chronicle_search,
    "chronicle_patterns": tool_chronicle_patterns,
    "chronicle_unfinished": tool_chronicle_unfinished,
}


def handle_request(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}

    if not isinstance(method, str):
        return _error_response(req_id, -32600, "Invalid Request: missing method")

    # Notifications have no id and expect no response
    if method == "notifications/initialized":
        return None
    if method.startswith("notifications/"):
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver or PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": TOOLS},
        }

    if method == "tools/call":
        if not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object")
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _error_response(req_id, -32602, "Invalid params: arguments must be object")
        handler = TOOL_HANDLERS.get(name)
        if not handler:
            return _error_response(req_id, -32602, f"Unknown tool: {name}")
        try:
            result = handler(arguments)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            _log(f"Tool '{name}' failed: {exc}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    return _error_response(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _log(f"JSON parse error: {exc}")
            _send(_error_response(None, -32700, f"Parse error: {exc}"))
            continue

        if not isinstance(req, dict):
            _send(_error_response(None, -32600, "Invalid Request: expected JSON object"))
            continue

        try:
            resp = handle_request(req)
        except Exception as exc:
            _log(f"Unhandled error: {exc}")
            resp = _error_response(req.get("id"), -32603, f"Internal error: {exc}")

        if resp is not None:
            _send(resp)


if __name__ == "__main__":
    main()

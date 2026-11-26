#!/usr/bin/env python3
"""
zoth-memory-vault — CLI for Chronicle Vault (Hermes + AGY Consolidated Memory & Pattern Intelligence).
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from analyzer import run_analysis
from categorizer import get_taxonomy_summary, run_categorization
from continuity import (
    detect_live_sessions,
    mine_continuity_items,
    preflight_prompt,
    recall_context,
    resolve_continuity_items,
)
from db import get_conn, init_db
from digest import compute_digest
from ingest import run_full_ingest
from memory_sync import preview_target_diff
from server import build_rules_markdown, run_server
from watchlist import run_watchlist_and_phrases


def cmd_stats(as_json: bool):
    init_db().close()
    conn = get_conn(readonly=True)
    totals = dict(conn.execute(
        """
        SELECT COUNT(*) as conversations,
               COALESCE(SUM(total_messages),0) as messages,
               COALESCE(SUM(user_turns),0) as user_turns,
               COALESCE(SUM(correction_count),0) as corrections,
               COALESCE(SUM(fluff_count),0) as fluff,
               COALESCE(SUM(stall_chains),0) as stall_chains,
               ROUND(COALESCE(AVG(friction_score),0),1) as avg_friction
        FROM conversations
        """
    ).fetchone())
    sources = [dict(r) for r in conn.execute("SELECT id, label, conversations_count, messages_count FROM sources ORDER BY id").fetchall()]
    rules = conn.execute("SELECT COUNT(*) FROM rules WHERE enabled=1").fetchone()[0]
    conn.close()
    payload = {"totals": totals, "active_rules": rules, "sources": sources}
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Chronicle Vault — {totals['conversations']:,} conversations | {totals['messages']:,} messages | avg friction {totals['avg_friction']}/100")
        print(f"  Corrections: {totals['corrections']:,} | Agent Fluff: {totals['fluff']:,} | Stall Chains: {totals['stall_chains']:,} | Active Rules: {rules}")
        for s in sources:
            print(f"  - {s['label']:24s}: {s['conversations_count']:4d} convs, {s['messages_count']:7d} msgs")


def cmd_patterns(category: str, as_json: bool):
    conn = get_conn(readonly=True)
    if category and category != "all":
        rows = [dict(r) for r in conn.execute("SELECT * FROM patterns WHERE category=? AND occurrences>0 ORDER BY impact_score DESC", (category,)).fetchall()]
    else:
        rows = [dict(r) for r in conn.execute("SELECT * FROM patterns WHERE occurrences>0 ORDER BY impact_score DESC").fetchall()]
    conn.close()
    if as_json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"[{r['category']:14s}|{r['polarity']:8s}] {r['title']} — {r['occurrences']:,} hits across {r['affected_sessions']} sessions (impact {r['impact_score']}, status={r['status']})")
            print(f"   Shift: {r['suggested_shift']}")


def cmd_search(query: str, source: str, limit: int, as_json: bool):
    conn = get_conn(readonly=True)
    safe_q = '"' + query.replace('"', '""') + '"'
    where = "AND c.family = ?" if source and source != "all" else ""
    params = [safe_q] + ([source] if source and source != "all" else []) + [limit]
    rows = [
        dict(r) for r in conn.execute(
            f"""
            SELECT DISTINCT c.id, c.family, c.profile, c.title, c.started_iso, c.friction_score, c.total_messages
            FROM conversations c
            JOIN messages_fts f ON f.conversation_id = c.id
            WHERE messages_fts MATCH ? {where}
            ORDER BY c.started_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    ]
    conn.close()
    if as_json:
        print(json.dumps(rows, indent=2))
    else:
        print(f"Found {len(rows)} matching conversations for '{query}':")
        for r in rows:
            print(f"  [{r['family']}:{r['profile']}] {r['started_iso'][:16]} | friction={r['friction_score']} | {r['title'][:80]}")


def main():
    ap = argparse.ArgumentParser(prog="zoth-memory-vault", description="Chronicle Vault — Contained Hermes + AGY Memory & Pattern Intelligence")
    sub = ap.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="Start the Chronicle Vault web workstation")
    p_serve.add_argument("--port", type=int, default=8161)
    p_serve.add_argument("--host", type=str, default="127.0.0.1")

    sub.add_parser("sync", help="Read-only full ingest from Hermes + AGY and re-run pattern mining")
    p_sr = sub.add_parser("sync-recent", help="Fast watermarked incremental sync of Hermes + AGY sessions modified in last N hours")
    p_sr.add_argument("--hours", type=float, default=24.0)
    p_sr.add_argument("--dry-run", action="store_true", help="Report what would sync with zero DB writes")
    p_sr.add_argument("--json", action="store_true", help="Emit strict JSON output")
    p_sr.add_argument("--status", action="store_true", help="Report DB permissions, watermarks, latest sync run, and systemd timer state")
    p_sr.add_argument("--db", type=str, default=None, help="Override SQLite database path")
    p_sr.add_argument("--lock-file", type=str, default=None, help="Override cross-process fcntl.flock lockfile path")
    p_sr.add_argument("--redact-backfill", action="store_true", help="Idempotently redact any stored secret rows and refresh FTS5")
    sub.add_parser("mcp", help="Run zero-dependency JSON-RPC 2.0 MCP server over stdio")
    sub.add_parser("analyze", help="Re-run pattern mining over consolidated DB")

    p_stats = sub.add_parser("stats", help="Show consolidated vault statistics")
    p_stats.add_argument("--json", action="store_true")

    p_pat = sub.add_parser("patterns", help="List detected workflow and rhetorical patterns")
    p_pat.add_argument("--category", default="all", choices=["all", "user", "agent", "rhetoric", "sustainability"])
    p_pat.add_argument("--json", action="store_true")

    p_search = sub.add_parser("search", help="Full-text search across Hermes + AGY conversations")
    p_search.add_argument("query")
    p_search.add_argument("--source", default="all", choices=["all", "hermes", "agy"])
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--json", action="store_true")

    sub.add_parser("export-rules", help="Print curated workflow rules as Markdown")
    sub.add_parser("digest", help="Print weekly workflow coaching digest as Markdown")
    p_cat = sub.add_parser("categories", help="Show conversation domain, intent, and outcome breakdown")
    p_cat.add_argument("--json", action="store_true")

    p_rec = sub.add_parser("recall", help="Auto-connect a live prompt or topic to past Hermes+AGY memories, breakage risks & parked ideas")
    p_rec.add_argument("query")
    p_rec.add_argument("--project", default="")
    p_rec.add_argument("--json", action="store_true")

    p_live = sub.add_parser("live", help="Detect active Hermes & AGY sessions and emit live continuity briefs")
    p_live.add_argument("--json", action="store_true")

    p_pre = sub.add_parser("preflight", help="Lint a draft prompt against your history, breakage risks & clarity rules")
    p_pre.add_argument("draft")
    p_pre.add_argument("--json", action="store_true")

    p_pb = sub.add_parser("playbook", help="Print Personal Golden Prompt Playbook & Post-Mortems")
    p_pb.add_argument("--json", action="store_true")

    p_mod = sub.add_parser("models", help="Show Model & Profile Performance Matrix across domains")
    p_mod.add_argument("--json", action="store_true")

    p_res = sub.add_parser("resolve", help="Mark continuity item(s) as resolved, dismissed, promoted, or open")
    p_res.add_argument("target", help="Continuity item ID, conversation_id, or search query")
    p_res.add_argument("--status", default="resolved", choices=["resolved", "dismissed", "promoted", "open"])
    p_res.add_argument("--type", dest="item_type", default="all", choices=["all", "unfinished", "innovation"])
    p_res.add_argument("--limit", type=int, default=20)
    p_res.add_argument("--json", action="store_true")

    args = ap.parse_args()
    if args.cmd == "serve":
        run_server(port=args.port, host=args.host)
    elif args.cmd == "sync":
        ing = run_full_ingest()
        ana = run_analysis()
        cat = run_categorization()
        wl = run_watchlist_and_phrases()
        cont = mine_continuity_items()
        print(json.dumps({"ingest": ing, "analysis": ana, "taxonomy": cat, "watchlist": wl, "continuity": cont}, indent=2))
    elif args.cmd == "sync-recent":
        from hermes_hook import get_sync_status, sync_recent, validate_hours
        from db import acquire_sync_lock, enforce_db_permissions, init_db, redact_existing_secrets, resolve_db_path

        try:
            validate_hours(args.hours)
        except ValueError as exc:
            ap.error(str(exc))

        if args.status:
            st = get_sync_status(db_path=args.db)
            if args.json:
                print(json.dumps(st, indent=2, allow_nan=False))
            else:
                t = st["timer"]
                dbi = st["db"]
                ls = st["last_sync"] or {}
                print(
                    f"Chronicle Vault Sync Status | DB: {dbi['name']} ({dbi['mode']}, {dbi['size_mb']} MB) "
                    f"| {st['totals']['conversations']} convs, {st['totals']['messages']} msgs, {st['totals']['watermarks']} watermarks"
                )
                print(
                    f"  Timer: {t['unit']} -> {t['active_state']} ({t['unit_file_state']}) | Next: {t.get('next_trigger') or 'n/a'} | Peak Mem: {t.get('mem_peak_mb') or 'n/a'} MB"
                )
                print(
                    f"  Last Sync: #{ls.get('id', '-')} [{ls.get('status', 'none')}] {ls.get('finished_at') or ls.get('started_at') or 'never'} — {ls.get('summary') or ''}"
                )
        elif args.redact_backfill:
            with acquire_sync_lock(args.lock_file, timeout=30.0):
                conn = init_db(db_path=args.db)
                try:
                    res = redact_existing_secrets(conn)
                    enforce_db_permissions(resolve_db_path(args.db))
                finally:
                    conn.close()
            print(json.dumps(res, indent=2, allow_nan=False))
        else:
            res = sync_recent(
                hours=args.hours,
                dry_run=args.dry_run,
                db_path=args.db,
                lock_file=args.lock_file,
            )
            print(json.dumps(res, indent=2, allow_nan=False))
    elif args.cmd == "mcp":
        from mcp_server import main as mcp_main
        mcp_main()
    elif args.cmd == "analyze":
        ana = run_analysis()
        cat = run_categorization()
        wl = run_watchlist_and_phrases()
        cont = mine_continuity_items()
        print(json.dumps({"analysis": ana, "taxonomy": cat, "watchlist": wl, "continuity": cont}, indent=2))
    elif args.cmd == "stats":
        cmd_stats(args.json)
    elif args.cmd == "patterns":
        cmd_patterns(args.category, args.json)
    elif args.cmd == "search":
        cmd_search(args.query, args.source, args.limit, args.json)
    elif args.cmd == "export-rules":
        conn = get_conn(readonly=True)
        rows = [dict(r) for r in conn.execute("SELECT * FROM rules ORDER BY target_file, id").fetchall()]
        conn.close()
        print(build_rules_markdown(rows))
    elif args.cmd == "digest":
        conn = get_conn(readonly=True)
        d = compute_digest(conn)
        conn.close()
        print(d["markdown"])
    elif args.cmd == "categories":
        conn = get_conn(readonly=True)
        tax = get_taxonomy_summary(conn)
        conn.close()
        if args.json:
            print(json.dumps(tax, indent=2))
        else:
            print("=== Domains ===")
            for c in tax["categories"]:
                print(f"  {c['category']:24s}: {c['sessions']:4d} convs (avg friction {c['avg_friction']})")
            print("=== Outcomes ===")
            for o in tax["outcomes"]:
                print(f"  {o['outcome']:24s}: {o['sessions']:4d} convs (avg friction {o['avg_friction']})")
    elif args.cmd == "recall":
        conn = get_conn(readonly=True)
        res = recall_context(conn, args.query, project=args.project)
        conn.close()
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(res["injectable_brief"])
    elif args.cmd == "live":
        conn = get_conn(readonly=True)
        res = detect_live_sessions(conn)
        conn.close()
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            for s in res["active_sessions"]:
                print(f"=== LIVE {s['family'].upper()} ({s['modified_at']}) ===")
                print(s["recall"]["injectable_brief"])
                print()
    elif args.cmd == "preflight":
        conn = get_conn(readonly=True)
        res = preflight_prompt(conn, args.draft)
        conn.close()
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Preflight Score: {res['score']}/100")
            for c in res["checks"]:
                print(f"  [{c['level'].upper():6s}] {c['title']} — {c['advice']}")
            print("\n--- Tightened Prompt ---")
            print(res["tightened_prompt"])
    elif args.cmd == "playbook":
        from playbook import build_playbook, export_playbook_markdown
        conn = get_conn(readonly=True)
        if args.json:
            print(json.dumps(build_playbook(conn), indent=2))
        else:
            print(export_playbook_markdown(conn))
        conn.close()
    elif args.cmd == "models":
        from analytics import compute_model_matrix
        conn = get_conn(readonly=True)
        res = compute_model_matrix(conn)
        conn.close()
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print("=== Top Models (min 2 sessions) ===")
            for m in res["by_model"][:12]:
                print(f"  {m['model']:34s} | {m['sessions']:3d} sess | f:{m['avg_friction']:5.1f} | clean:{m['clean_ship_pct']:5.1f}% | {m['top_category']}")
    elif args.cmd == "resolve":
        conn = get_conn(readonly=False)
        res = resolve_continuity_items(conn, args.target, status=args.status, item_type=args.item_type, limit=args.limit)
        conn.close()
        if args.json:
            print(json.dumps(res, indent=2))
            if res.get("error") or res["updated"] == 0:
                sys.exit(1)
        else:
            if res.get("error"):
                print(f"Error: {res['error']}", file=sys.stderr)
                sys.exit(1)
            if res["updated"] == 0:
                print(f"No matching continuity items found for '{args.target}'.")
                sys.exit(1)
            print(f"Marked {res['updated']} continuity item(s) as '{res['status']}':")
            for it in res["items"]:
                print(f"  [#{it['id']} | {it['item_type']} | {it['status']}] {it['title'][:80]} ({it['conversation_id']})")
    else:
        ap.print_help()


if __name__ == "__main__":
    main()

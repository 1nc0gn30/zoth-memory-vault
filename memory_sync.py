#!/usr/bin/env python3
"""
Chronicle Vault — Safe, Backup-Protected Sync to Hermes Memory Files.
Uses clearly fenced blocks (<!-- CHRONICLE-VAULT-RULES:START/END -->) so
existing hand-written notes in MEMORY.md, USER.md, and SOUL.md are NEVER overwritten.
Always creates a timestamped backup before applying any change.
"""

import difflib
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

from db import DATA_DIR, init_db

HOME = Path.home()
BACKUP_DIR = DATA_DIR / "backups"

TARGET_PATHS: Dict[str, Path] = {
    "MEMORY.md": HOME / ".hermes" / "memories" / "MEMORY.md",
    "USER.md": HOME / ".hermes" / "memories" / "USER.md",
    "HERMES_SOUL": HOME / ".hermes" / "SOUL.md",
    "AGY_RULES": HOME / ".gemini" / "config" / "GEMINI.md",
}

START_MARKER = "<!-- CHRONICLE-VAULT-RULES:START -->"
END_MARKER = "<!-- CHRONICLE-VAULT-RULES:END -->"


def render_fenced_block(rules_rows) -> str:
    if not rules_rows:
        return ""
    lines = [
        START_MARKER,
        "## Chronicle Vault Standing Rules",
        "",
    ]
    for r in rules_rows:
        lines.append(f"- **{r['title']}**: {r['directive'].strip().replace(chr(10), ' ')}")
        if r["remove_phrase"]:
            lines.append(f"  - _Remove_: {r['remove_phrase']}")
        if r["replace_with"]:
            lines.append(f"  - _Shift_: {r['replace_with']}")
    lines.append(END_MARKER)
    return "\n".join(lines) + "\n"


def splice_fenced_block(existing: str, block: str) -> str:
    if START_MARKER in existing and END_MARKER in existing:
        before = existing.split(START_MARKER, 1)[0].rstrip()
        after = existing.split(END_MARKER, 1)[1].lstrip("\n")
        if not block:
            return (before + ("\n\n" + after if after else "\n")).lstrip("\n")
        return f"{before}\n\n{block}" + (f"\n{after}" if after else "")
    if not block:
        return existing
    sep = "\n\n" if existing.strip() else ""
    return existing.rstrip() + sep + block


def preview_target_diff(conn, target_file: str) -> dict:
    if target_file not in TARGET_PATHS:
        return {"error": f"Unsupported target '{target_file}'. Choose MEMORY.md, USER.md, HERMES_SOUL, or AGY_RULES."}
    path = TARGET_PATHS[target_file]
    current = path.read_text(errors="replace") if path.exists() else ""

    rules = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM rules WHERE enabled=1 AND target_file=? ORDER BY id ASC",
            (target_file,),
        ).fetchall()
    ]
    block = render_fenced_block(rules)
    proposed = splice_fenced_block(current, block)

    diff_lines = list(
        difflib.unified_diff(
            current.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile=f"{path.name} (current)",
            tofile=f"{path.name} (proposed)",
            n=2,
        )
    )
    return {
        "target_file": target_file,
        "path": str(path),
        "exists": path.exists(),
        "rules_count": len(rules),
        "changed": current != proposed,
        "diff": "".join(diff_lines) if diff_lines else "No changes — target file already matches active rules.",
        "proposed_preview": proposed,
    }


def apply_target_safely(conn, target_file: str) -> dict:
    prev = preview_target_diff(conn, target_file)
    if "error" in prev:
        return prev
    if not prev["changed"]:
        return {**prev, "applied": False, "message": "No changes needed."}

    path = TARGET_PATHS[target_file]
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    safe_name = f"{target_file.replace('/', '_')}.{ts}.bak"
    backup_path = BACKUP_DIR / safe_name

    if path.exists():
        shutil.copy2(path, backup_path)
    else:
        backup_path.write_text("", encoding="utf-8")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prev["proposed_preview"], encoding="utf-8")

    # Refresh memory snapshot in vault DB
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    snap_id = f"hermes:{path.name}"
    conn.execute(
        "INSERT OR REPLACE INTO memory_snapshots (id, source_label, path, content, captured_at) VALUES (?,?,?,?,?)",
        (snap_id, f"Hermes {path.name}", str(path), prev["proposed_preview"], now),
    )
    conn.commit()

    return {
        "applied": True,
        "target_file": target_file,
        "path": str(path),
        "backup": safe_name,
        "rules_count": prev["rules_count"],
        "message": f"Applied {prev['rules_count']} rules to {path.name} (backup saved: {safe_name}).",
    }


def list_backups() -> List[dict]:
    if not BACKUP_DIR.exists():
        return []
    out = []
    for p in sorted(BACKUP_DIR.glob("*.bak"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
        out.append({
            "name": p.name,
            "size": p.stat().st_size,
            "modified_at": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).astimezone().isoformat(timespec="seconds"),
        })
    return out


def rollback_backup(backup_name: str) -> dict:
    p = (BACKUP_DIR / backup_name).resolve()
    if not str(p).startswith(str(BACKUP_DIR.resolve())) or not p.exists():
        return {"error": "Backup file not found."}
    prefix = backup_name.split(".", 1)[0]
    target_key = None
    for k in TARGET_PATHS:
        if backup_name.startswith(k + "."):
            target_key = k
            break
    if not target_key:
        return {"error": f"Cannot determine target file from backup name '{backup_name}'."}
    dest = TARGET_PATHS[target_key]
    shutil.copy2(p, dest)
    return {"rolled_back": True, "target_file": target_key, "path": str(dest), "from_backup": backup_name}

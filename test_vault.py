#!/usr/bin/env python3
"""
Chronicle Vault — Automated End-to-End Verification Suite.
Tests HTTP API endpoints, FTS5 search, continuity recall, preflight linting,
safe memory-sync diff preview, and CLI subcommands.
"""

import json
import subprocess
import sys
import urllib.request

BASE = "http://127.0.0.1:8161"


def get_json(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        assert r.status == 200, f"{path} returned {r.status}"
        return json.loads(r.read().decode("utf-8"))


def post_json(path, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status in (200, 201), f"POST {path} returned {r.status}"
        return json.loads(r.read().decode("utf-8"))


def main():
    h = get_json("/health")
    assert h["status"] == "ok" and h["conversations"] > 500 and h["messages"] > 100000
    print(f"[PASS] /health: {h['conversations']} convs, {h['messages']} msgs")

    ov = get_json("/api/overview")
    assert ov["taxonomy"]["categories"] and ov["top_patterns"]
    print(f"[PASS] /api/overview: {len(ov['taxonomy']['categories'])} domains, {ov['active_rules']} active rules")

    dg = get_json("/api/digest")
    assert dg["highlights"] and dg["weekly"]
    print(f"[PASS] /api/digest: {len(dg['weekly'])} weekly buckets, day={dg['day_avg_friction']} vs night={dg['night_avg_friction']}")

    pats = get_json("/api/patterns")
    assert len(pats["patterns"]) >= 12
    print(f"[PASS] /api/patterns: {len(pats['patterns'])} patterns")

    dets = get_json("/api/detectors")
    assert len(dets["detectors"]) >= 6
    print(f"[PASS] /api/detectors: {len(dets['detectors'])} custom detectors")

    ph = get_json("/api/phrases?bucket=agent_opener")
    assert len(ph["phrases"]) >= 10
    print(f"[PASS] /api/phrases: {len(ph['phrases'])} agent openers")

    convs = get_json("/api/conversations?q=screenshot&limit=5")
    assert convs["total"] > 0 and convs["conversations"]
    print(f"[PASS] /api/conversations FTS5: {convs['total']} hits for 'screenshot'")

    co = get_json("/api/continuity/overview")
    assert co["counts"]["unfinished_open"] > 0
    print(f"[PASS] /api/continuity/overview: {co['counts']}")

    rec = post_json("/api/continuity/recall", {"query": "zoth-studio bolt proxy"})
    assert rec["related_memories"] and "<CHRONICLE_CONTINUITY_BRIEF>" in rec["injectable_brief"]
    print(f"[PASS] /api/continuity/recall: {len(rec['related_memories'])} related memories, {len(rec['breakage_warnings'])} breakage warnings")

    pre = post_json("/api/continuity/preflight", {"draft": "fix everything in zoth-studio"})
    assert 20 <= pre["score"] <= 100 and pre["checks"] and pre["tightened_prompt"]
    print(f"[PASS] /api/continuity/preflight: score={pre['score']}/100, {len(pre['checks'])} checks")

    for tgt in ("MEMORY.md", "USER.md", "HERMES_SOUL", "AGY_RULES"):
        pv = get_json(f"/api/memory-sync/preview?target={tgt}")
        assert pv["exists"] is True
    print("[PASS] /api/memory-sync/preview: all 4 targets (MEMORY.md, USER.md, HERMES_SOUL, AGY_RULES) verified")

    cli_out = subprocess.check_output(["zoth-memory-vault", "stats", "--json"], text=True)
    cli_data = json.loads(cli_out)
    assert cli_data["totals"]["conversations"] == h["conversations"]
    print("[PASS] CLI zoth-memory-vault stats --json matches live server")

    pb = get_json("/api/playbook")
    assert len(pb["golden_prompts"]) >= 8 and len(pb["post_mortems"]) >= 5
    print(f"[PASS] /api/playbook: {len(pb['golden_prompts'])} golden prompts, {len(pb['post_mortems'])} post-mortems")

    mx = get_json("/api/analytics/models")
    assert len(mx["by_model"]) >= 5 and len(mx["domain_best_model"]) >= 5
    print(f"[PASS] /api/analytics/models: {len(mx['by_model'])} models, {len(mx['domain_best_model'])} domain winners")

    mcp_in = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n'
    from pathlib import Path
    mcp_script = str(Path(__file__).resolve().parent / "mcp_server.py")
    mcp_out = subprocess.check_output(["python3", mcp_script], input=mcp_in, text=True)
    mcp_lines = [json.loads(l) for l in mcp_out.strip().splitlines() if l.strip()]
    assert len(mcp_lines) == 2 and len(mcp_lines[1]["result"]["tools"]) == 5
    print("[PASS] mcp_server.py stdio JSON-RPC 2.0: 5 MCP tools verified")

    # Test continuity item resolution persistence across mine_continuity_items() / sync-recent
    from continuity import mine_continuity_items

    open_items = get_json("/api/continuity/overview?status=open")["items"]
    assert open_items, "Expected at least one open continuity item to test resolution persistence"
    sample = open_items[0]
    sample_id = sample["id"]
    sample_cid = sample["conversation_id"]
    sample_type = sample["item_type"]
    try:
        res_post = post_json("/api/continuity/resolve", {"id": sample_id, "status": "resolved"})
        assert res_post["updated"] == 1 and res_post["items"][0]["status"] == "resolved"

        # Re-run continuity mining (same step invoked by sync-recent) and verify resolved status persists
        mine_continuity_items()
        resolved_after = get_json(f"/api/continuity/overview?type={sample_type}&status=resolved")["items"]
        open_after = get_json(f"/api/continuity/overview?type={sample_type}&status=open")["items"]
        assert any(it["conversation_id"] == sample_cid and it["status"] == "resolved" for it in resolved_after), (
            f"Resolved continuity item {sample_cid} did not persist after mine_continuity_items()"
        )
        assert not any(it["conversation_id"] == sample_cid for it in open_after), (
            f"Resolved continuity item {sample_cid} reappeared as open after mine_continuity_items()"
        )

        # Verify CLI `zoth-memory-vault resolve` can cleanly restore it back to open
        cli_reopen = subprocess.check_output(
            ["zoth-memory-vault", "resolve", sample_cid, "--type", sample_type, "--status", "open", "--json"],
            text=True,
        )
        reopen_data = json.loads(cli_reopen)
        assert reopen_data["updated"] >= 1 and reopen_data["items"][0]["status"] == "open"
        print(f"[PASS] continuity resolve persistence + CLI resolve verified on {sample_cid}")
    finally:
        # Ensure original open state is restored even if an assertion failed
        try:
            post_json("/api/continuity/resolve", {"conversation_id": sample_cid, "type": sample_type, "status": "open"})
        except Exception:
            pass

    print("\nALL 16 END-TO-END CHECKS PASSED.")


if __name__ == "__main__":
    main()

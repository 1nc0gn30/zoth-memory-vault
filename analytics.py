#!/usr/bin/env python3
"""
Chronicle Vault — Model & Profile Performance Matrix Analytics Engine.
Aggregates consolidated Hermes + AGY conversation telemetry across:
  1. by_model: normalized model performance (min 2 sessions, skip unattributed empty models)
  2. by_profile: (family, profile) breakdown of volume, friction, clean-ship %, corrections, stalls
  3. domain_best_model: lowest-friction model and profile per primary_category (>= 3 sessions)
"""

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Tuple

from db import get_conn

RE_MODEL_TAG_SUFFIX = re.compile(r":(?:free|latest|us|nitro|beta|alpha|exacto)$", re.IGNORECASE)


def normalize_model(raw: str) -> str:
    """Normalize provider/routing tag variants while preserving parameter-size tags (e.g. :1.5b, :27b)."""
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return ""
    return RE_MODEL_TAG_SUFFIX.sub("", cleaned).strip()


def _select_lowest_friction(candidates: List[dict]) -> dict:
    """
    Pick the lowest-friction candidate in a domain while avoiding empty single-ping
    exploratory ties (0 friction, 0% clean ships) when shipped candidates exist.
    """
    if not candidates:
        return {}

    shipped_multi = [c for c in candidates if c["clean_ships"] > 0 and c["sessions"] >= 2]
    if shipped_multi:
        pool = shipped_multi
    else:
        shipped_any = [c for c in candidates if c["clean_ships"] > 0]
        if shipped_any:
            pool = shipped_any
        else:
            multi = [c for c in candidates if c["sessions"] >= 2]
            pool = multi if multi else candidates

    pool.sort(key=lambda c: (c["avg_friction"], -c["clean_ship_pct"], -c["sessions"], c["label"]))
    return pool[0]


def compute_model_matrix(conn) -> dict:
    """Aggregate normalized model, profile, and domain-winner metrics from conversations."""
    rows = conn.execute(
        """
        SELECT id, family, profile, model, primary_category, outcome_status,
               total_messages, input_tokens, output_tokens,
               tool_errors, correction_count, stall_chains, friction_score
        FROM conversations
        """
    ).fetchall()

    model_buckets: Dict[str, dict] = defaultdict(lambda: {
        "families": set(),
        "sessions": 0,
        "friction_sum": 0.0,
        "clean_ships": 0,
        "stalls_sum": 0,
        "tool_errors_sum": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "categories": Counter(),
    })

    profile_buckets: Dict[Tuple[str, str], dict] = defaultdict(lambda: {
        "sessions": 0,
        "messages": 0,
        "friction_sum": 0.0,
        "clean_ships": 0,
        "corrections": 0,
        "stalls": 0,
    })

    cat_totals: Counter = Counter()
    cat_models: Dict[str, Dict[str, dict]] = defaultdict(lambda: defaultdict(lambda: {
        "families": set(),
        "sessions": 0,
        "friction_sum": 0.0,
        "clean_ships": 0,
    }))
    cat_profiles: Dict[str, Dict[Tuple[str, str], dict]] = defaultdict(lambda: defaultdict(lambda: {
        "sessions": 0,
        "friction_sum": 0.0,
        "clean_ships": 0,
    }))

    unattributed_sessions = 0

    for r in rows:
        fam = (r["family"] or "unknown").strip()
        prof = (r["profile"] or "default").strip()
        norm_model = normalize_model(r["model"] or "")
        cat = (r["primary_category"] or "General & Quick Ops").strip()
        is_clean = (r["outcome_status"] == "Clean Ship")
        friction = float(r["friction_score"] or 0.0)
        stalls = int(r["stall_chains"] or 0)
        tool_errs = int(r["tool_errors"] or 0)
        corrs = int(r["correction_count"] or 0)
        msgs = int(r["total_messages"] or 0)
        in_tok = int(r["input_tokens"] or 0)
        out_tok = int(r["output_tokens"] or 0)

        cat_totals[cat] += 1

        # Profile aggregation
        pb = profile_buckets[(fam, prof)]
        pb["sessions"] += 1
        pb["messages"] += msgs
        pb["friction_sum"] += friction
        pb["clean_ships"] += 1 if is_clean else 0
        pb["corrections"] += corrs
        pb["stalls"] += stalls

        cp = cat_profiles[cat][(fam, prof)]
        cp["sessions"] += 1
        cp["friction_sum"] += friction
        cp["clean_ships"] += 1 if is_clean else 0

        # Model aggregation (skip empty)
        if not norm_model:
            unattributed_sessions += 1
            continue

        mb = model_buckets[norm_model]
        mb["families"].add(fam)
        mb["sessions"] += 1
        mb["friction_sum"] += friction
        mb["clean_ships"] += 1 if is_clean else 0
        mb["stalls_sum"] += stalls
        mb["tool_errors_sum"] += tool_errs
        mb["input_tokens"] += in_tok
        mb["output_tokens"] += out_tok
        mb["categories"][cat] += 1

        cm = cat_models[cat][norm_model]
        cm["families"].add(fam)
        cm["sessions"] += 1
        cm["friction_sum"] += friction
        cm["clean_ships"] += 1 if is_clean else 0

    # Format by_model (min 2 sessions)
    by_model: List[dict] = []
    for mod, d in model_buckets.items():
        s = d["sessions"]
        if s < 2:
            continue
        fams = sorted(d["families"])
        family_label = fams[0] if len(fams) == 1 else "both"
        top_cat = d["categories"].most_common(1)[0][0] if d["categories"] else "General & Quick Ops"
        by_model.append({
            "model": mod,
            "family": family_label,
            "sessions": s,
            "avg_friction": round(d["friction_sum"] / s, 1),
            "clean_ship_pct": round((d["clean_ships"] / s) * 100.0, 1),
            "avg_stalls": round(d["stalls_sum"] / s, 2),
            "avg_tool_errors": round(d["tool_errors_sum"] / s, 2),
            "total_input_tokens": d["input_tokens"],
            "total_output_tokens": d["output_tokens"],
            "top_category": top_cat,
        })
    by_model.sort(key=lambda x: (-x["sessions"], x["avg_friction"], x["model"]))

    # Format by_profile
    by_profile: List[dict] = []
    for (fam, prof), d in profile_buckets.items():
        s = d["sessions"]
        by_profile.append({
            "family": fam,
            "profile": prof,
            "sessions": s,
            "messages": d["messages"],
            "avg_friction": round(d["friction_sum"] / s, 1),
            "clean_ship_pct": round((d["clean_ships"] / s) * 100.0, 1),
            "corrections": d["corrections"],
            "stalls": d["stalls"],
        })
    by_profile.sort(key=lambda x: (-x["sessions"], x["avg_friction"], x["family"], x["profile"]))

    # Format domain_best_model (primary_category with >= 3 sessions)
    domain_best_model: List[dict] = []
    for cat, total_sess in cat_totals.most_common():
        if total_sess < 3:
            continue

        model_cands = []
        for mod, md in cat_models[cat].items():
            s = md["sessions"]
            fams = sorted(md["families"])
            model_cands.append({
                "label": mod,
                "family": fams[0] if len(fams) == 1 else "both",
                "sessions": s,
                "clean_ships": md["clean_ships"],
                "avg_friction": round(md["friction_sum"] / s, 1),
                "clean_ship_pct": round((md["clean_ships"] / s) * 100.0, 1),
            })
        best_mod = _select_lowest_friction(model_cands)

        prof_cands = []
        for (fam, prof), pd in cat_profiles[cat].items():
            s = pd["sessions"]
            prof_cands.append({
                "label": f"{fam}:{prof}",
                "family": fam,
                "profile": prof,
                "sessions": s,
                "clean_ships": pd["clean_ships"],
                "avg_friction": round(pd["friction_sum"] / s, 1),
                "clean_ship_pct": round((pd["clean_ships"] / s) * 100.0, 1),
            })
        best_prof = _select_lowest_friction(prof_cands)

        domain_best_model.append({
            "category": cat,
            "total_sessions": total_sess,
            "model": best_mod.get("label", ""),
            "model_family": best_mod.get("family", ""),
            "model_sessions": best_mod.get("sessions", 0),
            "model_avg_friction": best_mod.get("avg_friction", 0.0),
            "model_clean_ship_pct": best_mod.get("clean_ship_pct", 0.0),
            "profile": best_prof.get("label", ""),
            "profile_family": best_prof.get("family", ""),
            "profile_name": best_prof.get("profile", ""),
            "profile_sessions": best_prof.get("sessions", 0),
            "profile_avg_friction": best_prof.get("avg_friction", 0.0),
            "profile_clean_ship_pct": best_prof.get("clean_ship_pct", 0.0),
            "avg_friction": best_mod.get("avg_friction", best_prof.get("avg_friction", 0.0)),
            "clean_ship_pct": best_mod.get("clean_ship_pct", best_prof.get("clean_ship_pct", 0.0)),
        })

    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    return {
        "generated_at": now,
        "total_conversations": len(rows),
        "unattributed_model_sessions": unattributed_sessions,
        "models_tracked": len(by_model),
        "profiles_tracked": len(by_profile),
        "domains_ranked": len(domain_best_model),
        "by_model": by_model,
        "by_profile": by_profile,
        "domain_best_model": domain_best_model,
    }


if __name__ == "__main__":
    c = get_conn(readonly=True)
    try:
        matrix = compute_model_matrix(c)
    finally:
        c.close()
    print(json.dumps(matrix, indent=2))

#!/usr/bin/env python3
"""Dedup detector signals for the reminder hook.

Reads detector JSON on stdin, keeps a seen-state file, prints
{"new": [trimmed signals]}. Same symbol+type within 6h is suppressed
unless the score improved by >=10. --dry-run does not write state.
"""
import json
import sys
import time

COOLDOWN = 6 * 3600
KEEP = ("symbol", "name", "type", "side", "score", "score_breakdown", "price",
        "level", "entry_zone", "entry_note", "stop", "tp1", "tp2", "rr_tp1",
        "vol_ratio", "change_24h_pct", "candle_time", "reasons",
        "invalidation", "risk", "chart_url", "pnl_10u_margin_10x", "recommended")


def main():
    state_path = sys.argv[1]
    dry = len(sys.argv) > 2 and sys.argv[2] == "--dry-run"
    data = json.load(sys.stdin)
    try:
        seen = json.load(open(state_path))
    except Exception:
        seen = {}
    now = time.time()
    fresh = []
    for sig in data.get("signals", [])[:3]:
        key = sig["symbol"] + "|" + sig["type"]
        prev = seen.get(key)
        if prev and now - prev["ts"] < COOLDOWN and sig["score"] < prev["score"] + 10:
            continue
        fresh.append({k: sig.get(k) for k in KEEP})
        seen[key] = {"ts": now, "score": sig["score"]}
    # prune old entries
    seen = {k: v for k, v in seen.items() if now - v["ts"] < 7 * 86400}
    if not dry:
        with open(state_path, "w") as fh:
            json.dump(seen, fh)
    print(json.dumps({"new": fresh, "scanned": data.get("scanned"),
                      "failed": data.get("failed"),
                      "scanned_at": data.get("scanned_at")}, ensure_ascii=False))


if __name__ == "__main__":
    main()

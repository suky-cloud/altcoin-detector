#!/usr/bin/env python3
"""Deduplicate detector JSON by symbol, type and timeframe for six hours."""
import argparse
import contextlib
import fcntl
import json
import math
import os
import sys
import tempfile
import time

from detector import REMINDER_SCORE

COOLDOWN = 6 * 3600
# Alert gate (2026-12-24 user decision): only strong, liquid signals remind.
# Logging still records >=60 for forward validation of the filtered-out pool.
ALERT_SCORE = 75
ALERT_MIN_QUOTE_VOLUME_24H = 50_000_000
KEEP = ("symbol", "name", "type", "timeframe", "side", "score", "score_breakdown", "price",
        "level", "entry_zone", "entry_note", "stop", "tp1", "tp2", "rr_tp1",
        "vol_ratio", "change_24h_pct", "quote_volume_24h", "candle_time", "reasons", "note",
        "raw_score", "score_cap", "invalidation", "risk", "chart_url",
        "pnl_10u_margin_10x", "recommended", "regime", "regime_adj",
        "funding_rate", "funding_rate_pct", "next_funding_time")


def load_state(path, now):
    try:
        with open(path, encoding="utf-8") as fh:
            seen = json.load(fh)
    except FileNotFoundError:
        return {}
    if not isinstance(seen, dict):
        raise ValueError("invalid state file")
    for record in seen.values():
        if not isinstance(record, dict) or type(record.get("ts")) not in (int, float):
            raise ValueError("invalid state record")
        if not math.isfinite(record["ts"]) or not 0 <= record["ts"] <= now:
            raise ValueError("invalid state timestamp")
    return {k: v for k, v in seen.items() if now - v["ts"] < 7 * 86400}


def save_state(path, seen):
    tmp = tempfile.NamedTemporaryFile("w", dir=os.path.dirname(os.path.abspath(path)),
                                      encoding="utf-8", delete=False)
    try:
        with tmp as fh:
            json.dump(seen, fh, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp.name, path)
        directory = os.open(os.path.dirname(os.path.abspath(path)), os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp.name)


def checked_signals(data, key):
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise ValueError(f"expected {key} list")
    for sig in data[key]:
        if (not isinstance(sig, dict) or type(sig.get("score")) not in (int, float)
                or not 0 <= sig["score"] <= 100
                or not all(isinstance(sig.get(k), str) and sig[k].strip() for k in ("symbol", "type"))
                or sig.get("timeframe", "15m") not in ("15m", "1h")):
            raise ValueError("invalid signal")
    return data[key]


def incomplete(data):
    return bool(data.get("errors") or data.get("failed") or data.get("scanned") == 0)


def select_signals(signals, seen, now):
    fresh = []
    for sig in sorted(signals, key=lambda s: -s["score"]):
        if not ALERT_SCORE <= sig["score"] <= 100:
            continue
        if (sig.get("quote_volume_24h") or 0) < ALERT_MIN_QUOTE_VOLUME_24H:
            continue
        legacy_key = sig["symbol"] + "|" + sig["type"]
        timeframe = sig.get("timeframe", "15m")
        key = legacy_key + "|" + timeframe
        prev = seen.get(key)
        if timeframe == "15m":
            legacy = seen.get(legacy_key)
            if legacy and (not prev or legacy["ts"] > prev["ts"]):
                prev = legacy
        if prev and now - prev["ts"] < COOLDOWN:
            continue
        fresh.append({k: sig[k] for k in KEEP if k in sig})
        seen[key] = {"ts": now, "score": sig["score"]}
        if len(fresh) == 3:
            break
    return fresh


def process(data, state_path, dry, emit):
    """Hold the lock through delivery. Only a successful callback commits state."""
    lock = contextlib.nullcontext() if dry else open(os.fspath(state_path) + ".lock", "a")
    with lock as fh:
        if not dry:
            fcntl.flock(fh, fcntl.LOCK_EX)
        now = time.time()
        seen = load_state(state_path, now)
        fresh = select_signals(checked_signals(data, "signals"), seen, now)
        payload = {key: data.get(key) for key in ("scanned", "failed", "scanned_at", "regime")}
        payload.update(new=fresh, errors=data.get("errors", []), warnings=data.get("warnings", []))
        status = emit(payload)
        if not dry and type(status) is int and status == 0 and fresh:
            save_state(state_path, seen)
        if type(status) is not int:
            raise ValueError("missing delivery status")
        return status or int(incomplete(payload))


def print_payload(payload):
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False), flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("state_path")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.dry_run:
        print("standalone filter commits on stdout, use sender --state for delivery confirmation",
              file=sys.stderr)
    try:
        return process(json.load(sys.stdin), args.state_path, args.dry_run, print_payload)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"filter failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

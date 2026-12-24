#!/usr/bin/env python3
"""Read-only health check, intentionally independent of all detector modules."""
import argparse
import json
from pathlib import Path
import sys
import time


def check(state, now, hook_log=None):
    issues = []
    last = state / 'last_boundary'
    try:
        boundary = int(last.read_text().strip())
        age = now - boundary * 900
        mtime_age = now - last.stat().st_mtime
        if boundary <= 0 or age < 0 or mtime_age < -60:
            issues.append('invalid_boundary_or_clock')
        elif max(age, mtime_age) > 1800:
            issues.append('stale_boundary')
    except (OSError, ValueError):
        issues.append('missing_or_invalid_boundary')
    if (state / 'pending.json').exists():
        issues.append('pending_scan_or_delivery')
    if hook_log:
        try:
            latest = None
            with hook_log.open(encoding='utf-8') as fh:
                for line in fh:
                    row = json.loads(line)
                    if not row.get('dry_run'):
                        latest = row
            if not latest or now - latest['started_at_ms'] / 1000 > 1800:
                issues.append('no_recent_hook')
            if latest:
                if latest['outcome'] not in ('silent', 'wake'):
                    issues.append(latest['outcome'])
                if any(x.get('message') in ('feishu_failed', 'scan_failed')
                       for x in latest.get('script_logs', [])):
                    issues.append('hook_script_failure')
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            issues.append('unreadable_hook_log')
    return issues


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', required=True, type=Path)
    parser.add_argument('--hook-log', type=Path, help='only while using the legacy hook')
    args = parser.parse_args(argv)
    issues = check(args.state_dir, time.time(), args.hook_log)
    print(json.dumps(dict(status='alert' if issues else 'ok', issues=issues)))
    return int(bool(issues))


if __name__ == '__main__':
    sys.exit(main())

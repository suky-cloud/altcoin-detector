#!/usr/bin/env python3
"""One cron invocation. stdout is one JSON report for the chat relay."""
import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

import feishu_send
import hook_filter

ROOT = Path(__file__).resolve().parent
INTERVAL = 900
LOG_SCORE = 60


class RunError(Exception):
    """Safe, bounded diagnostics for the chat relay."""


def ssh(command, text, timeout):
    return subprocess.run(
        ['ssh', '-F', str(Path.home() / '.ssh/config'), '-o', 'BatchMode=yes',
         '-o', 'ConnectTimeout=15', 'btc-tokyo', command],
        input=text, capture_output=True, encoding='utf-8', timeout=timeout)


def scan():
    result = ssh(f'python3 -X utf8 - --min-score {LOG_SCORE}',
                 (ROOT / 'detector.py').read_text(encoding='utf-8'), 120)
    if result.returncode not in (0, 1) or not result.stdout.strip():
        raise RunError(f'scan process exit={result.returncode}')
    data = json.loads(result.stdout)
    if result.returncode and not hook_filter.incomplete(data):
        raise RunError('scan exit inconsistent with output')
    return data


def send(text):
    # No project installation on the remote host. Send only code via -c and text via stdin.
    chat = os.environ.get('ALT_DETECTOR_CHAT_ID', '').strip()
    if not chat:
        raise RunError('ALT_DETECTOR_CHAT_ID missing')
    source = (ROOT / 'feishu_app_send.py').read_text(encoding='utf-8')
    command = shlex.join(['env', 'ALT_DETECTOR_ENV_FILE=/home/btc/app/.env',
                          'ALT_DETECTOR_CHAT_ID=' + chat, 'python3', '-X', 'utf8',
                          '-c', source, '--send-text'])
    result = ssh(command, text, 55)
    if result.returncode or result.stdout.strip() != 'sent':
        # Never relay arbitrary SSH stderr, credentials, URLs or API response bodies.
        reason = re.search(r'^app send failed: ([a-zA-Z0-9_ =-]{1,64})$', result.stderr, re.M)
        detail = reason[1] if reason else 'no acknowledgement'
        raise RunError(f'app exit={result.returncode} {detail}')


def line(obj):
    return (json.dumps(obj, ensure_ascii=False, allow_nan=False) + '\n').encode()


def append(path, content, offset=None):
    """Resume only an identical partial append. Never truncate a foreign writer."""
    with path.open('a+b') as fh:
        if offset is not None:
            if fh.tell() < offset or fh.tell() > offset + len(content):
                raise RunError('signal log size changed')
            if offset:
                fh.seek(offset - 1)
                if fh.read(1) != b'\n':
                    raise RunError('incomplete previous signal log record')
            fh.seek(offset)
            written = fh.read()
            if not content.startswith(written):
                raise RunError('signal log conflict')
            content = content[len(written):]
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())


def scan_boundary(data):
    stamp = dt.datetime.fromisoformat(data['scanned_at'].replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise RunError('scan timezone missing')
    return int(stamp.timestamp()) // INTERVAL


def validate(data, boundary, report):
    line(data)  # reject non-finite numbers before persistence or delivery
    counts = [data[k] for k in ('universe', 'scanned', 'failed')]
    if (any(type(n) is not int or n < 0 for n in counts) or counts[0] != sum(counts[1:])
            or not isinstance(data['errors'], list) or not isinstance(data.get('warnings', []), list)):
        raise RunError('invalid scan counts or diagnostics')
    report.update({k: data[k] for k in ('scanned_at', 'universe', 'scanned', 'failed')})
    report.update(errors=data['errors'][:5], error_count=len(data['errors']),
                  warnings=data.get('warnings', []), regime=data.get('regime'))
    if not data['scanned']:
        raise RunError('no successful scans')
    if scan_boundary(data) != boundary:
        raise RunError('scan boundary mismatch')
    signals = hook_filter.checked_signals(data, 'signals')
    data['signals'] = [s for s in signals if s['score'] >= LOG_SCORE]
    report['signal_count'] = len(data['signals'])


def run(args, report):
    state = args.state_dir
    dry = args.dry_run
    boundary = report['boundary']
    last_file = state / 'last_boundary'
    pending_file = state / 'pending.json'
    log = state / 'signal_log.jsonl'
    last = None
    if last_file.exists():
        last = json.loads(last_file.read_text())
        if type(last) is not int or not 0 < last <= boundary:
            raise RunError('invalid last_boundary')
        if last == boundary and not dry:
            report['status'] = 'already_done'
            return 0
        if last < boundary - 1:
            report['gap'] = dict(first=last + 1, last=boundary - 1, count=boundary - last - 1)

    pending = None
    if not dry and pending_file.exists():
        pending = json.loads(pending_file.read_text())
        if type(pending['boundary']) is not int or not 0 < pending['boundary'] <= boundary:
            raise RunError('invalid pending boundary')
        if pending['boundary'] < boundary:
            if last != pending['boundary']:
                report['expired_pending'] = pending['boundary']
            pending = None

    report['stage'] = 'scan'
    if pending:
        data = pending['scan']
        report['retry'] = True
    elif args.input:
        data = json.loads(args.input.read_text(encoding='utf-8'))
        boundary = report['boundary'] = scan_boundary(data)
        report.pop('gap', None)
    else:
        data = scan()
    validate(data, boundary, report)
    if not dry and int(time.time()) // INTERVAL != boundary:
        raise RunError('boundary expired during scan')

    report['stage'] = 'signal_log'
    if not dry:
        if not pending:
            pending = dict(boundary=boundary, scan=data, logged_at=int(time.time()),
                           offset=log.stat().st_size if log.exists() else 0)
            hook_filter.save_state(pending_file, pending)
        records = b''.join(line(dict(logged_at=pending['logged_at'], boundary=boundary,
                                     scanned_at=data['scanned_at'], signal=s))
                           for s in data['signals'])
        append(log, records, pending['offset'])
        # If interrupted after committing seen, never fill this batch with ranks 4-6.
        if 'selected' in pending:
            data = dict(data, signals=pending['selected'])

    def deliver(payload):
        report['new'] = payload['new']
        if not payload['new']:
            report['delivery'] = 'no_new'
            return 0
        report['stage'] = 'format'
        text = feishu_send.message_text(payload)
        if dry:
            report.update(delivery='preview', preview=text)
            return 0
        report['stage'] = 'save_selection'
        pending['selected'] = payload['new']
        hook_filter.save_state(pending_file, pending)
        if int(time.time()) // INTERVAL != boundary:
            raise RunError('boundary expired before send')
        report.update(stage='send', delivery='unconfirmed')
        send(text)
        report.update(stage='save_seen', delivery='sent')
        return 0

    report['stage'] = 'filter'
    code = hook_filter.process(data, state / 'seen.json', dry, deliver)
    report.update(status='partial' if code else 'ok', stage='complete')
    if not dry:
        report['stage'] = 'save_boundary'
        hook_filter.save_state(last_file, boundary)
        report['stage'] = 'cleanup'
        pending_file.unlink()
        report['stage'] = 'complete'
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--dry-run', action='store_true', default=os.getenv('HATCH_HOOK_DRY_RUN') == '1')
    parser.add_argument('--input', type=Path, help='offline fixture, requires --dry-run')
    args = parser.parse_args(argv)
    if args.input and not args.dry_run:
        parser.error('--input requires --dry-run')
    now = int(time.time())
    report = dict(started_at=now, boundary=now // INTERVAL, dry_run=args.dry_run,
                  stage='lock', new=[], delivery='not_attempted')
    lock = None
    try:
        if not args.dry_run:
            args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = (args.state_dir / 'run.lock').open('a')
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report['stage'] = 'state'
        code = run(args, report)
    except Exception as exc:
        code = 1
        report.update(status='error', error=str(exc) if isinstance(exc, RunError) else type(exc).__name__)
    try:
        if not args.dry_run and report['stage'] != 'lock' and report['status'] != 'already_done':
            append(args.state_dir / 'runs.jsonl', line(report))
    except OSError as exc:
        report.update(status='error', run_log_error=type(exc).__name__)
        code = 1
    finally:
        if lock:
            lock.close()
    print(json.dumps(report, ensure_ascii=False, allow_nan=False), flush=True)
    return code


if __name__ == '__main__':
    sys.exit(main())

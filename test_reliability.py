import datetime as dt
import fcntl
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import detector
import feishu_app_send as app
import feishu_send
import hook_filter
import run_scan
import watchdog
from test_detector import sample_signal, TICKER


def invoke(main, args, data):
    out, err = io.StringIO(), io.StringIO()
    with patch('sys.stdin', io.StringIO(json.dumps(data))), redirect_stdout(out), redirect_stderr(err):
        code = main(args)
    return code, out.getvalue(), err.getvalue()


class ScanHealthTests(unittest.TestCase):
    def tearDown(self):
        detector.STOP.clear()

    def test_no_universe_is_not_a_healthy_empty_scan(self):
        with patch.object(detector, 'request', return_value=[dict(TICKER, symbol='A')]):
            code, out, _ = invoke(detector.main, ['--symbols', ','], {})
        self.assertEqual(code, 1)
        self.assertIn('empty scan universe', json.loads(out)['errors'][0]['error'])

    def test_degradation_and_regime_rate_limit_are_distinct(self):
        for exc in (TimeoutError(), detector.RateLimited()):
            with patch.object(detector, 'request',
                              side_effect=[[dict(TICKER, symbol='A')], TimeoutError(), exc]), \
                    patch.object(detector, 'scan_symbol', return_value=[]) as scan:
                code, out, _ = invoke(detector.main, ['--symbols', 'A'], {})
            result = json.loads(out)
            if isinstance(exc, TimeoutError):
                self.assertEqual(code, 0)
                self.assertEqual([w['source'] for w in result['warnings']], ['funding', 'regime'])
            else:
                scan.assert_not_called()
                self.assertEqual((code, result['failed']), (1, 1))
                self.assertIn({'error': 'rate_limited'}, result['errors'])

    def test_postprocessing_failure_counts_symbol_once(self):
        with patch.object(detector, 'request', return_value=[dict(TICKER, symbol='A')]), \
                patch.object(detector, 'scan_symbol', return_value=[{}]):
            code, out, _ = invoke(detector.main, ['--symbols', 'A'], {})
        result = json.loads(out)
        self.assertEqual((code, result['scanned'], result['failed']), (1, 0, 1))


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'seen.json'
        env = dict(FEISHU_APP_ID='app', FEISHU_APP_SECRET='secret', FEISHU_BOT_GROUP_CHAT_ID='group')
        self.load = self.enterContext(patch.object(app, 'load_env', return_value=env))
        self.http = self.enterContext(patch('urllib.request.urlopen', side_effect=AssertionError('network')))
        self.data = dict(signals=[sample_signal()])
        self.token = dict(code=0, tenant_access_token='token')
        self.ack = dict(code=0, data=dict(message_id='mid'))

    def test_app_retry_only_after_verified_ack(self):
        for failure in (TimeoutError('secret'), dict(code=7, msg='secret'), dict(code=False),
                        dict(code=0), dict(code=0, data=dict(message_id='')), [], None):
            with patch.object(app, 'call', side_effect=[self.token, failure]):
                code, _, err = invoke(app.main, ['--state', str(self.path)], self.data)
            self.assertEqual(code, 1)
            self.assertNotIn('secret', err)
            self.assertFalse(self.path.exists())
        with patch.object(app, 'call', side_effect=[self.token, self.ack]) as call:
            for _ in range(2):
                self.assertEqual(invoke(app.main, ['--state', str(self.path)], self.data)[0], 0)
            self.assertEqual(call.call_count, 2)
        self.assertTrue(self.path.exists())

    def test_partial_delivery_ack_commits_but_returns_failure(self):
        self.data.update(scanned=1, errors=[{'error': 'timeout'}], failed=1)
        with patch.object(app, 'call', side_effect=[self.token, self.ack]):
            code, out, err = invoke(app.main, ['--state', str(self.path)], self.data)
        self.assertEqual((code, out.strip()), (1, 'sent'))
        self.assertIn('不完整', err)
        self.assertTrue(self.path.exists())

    def test_dry_run_skips_all_credentials_and_network(self):
        code, out, _ = invoke(app.main, ['--state', str(self.path), '--dry-run'], self.data)
        self.assertEqual(code, 0)
        self.assertIn('观察候选', out)
        self.assertEqual(invoke(app.main, ['--list-chats', '--dry-run'], {})[0], 1)
        self.load.assert_not_called()
        self.http.assert_not_called()
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_senders_reject_missing_payload_bad_score_or_zero_coverage(self):
        for main in (app.main, feishu_send.main):
            for data in ({}, [], dict(new=None), dict(new=[dict(sample_signal(), score=float('nan'))]),
                         dict(new=[], failed=1), dict(new=[], scanned=0)):
                self.assertEqual(invoke(main, ['--dry-run'], data)[0], 1)
        self.http.assert_not_called()

    def test_http_failure_cannot_be_overridden_by_body(self):
        self.http.side_effect = urllib.error.HTTPError(
            'https://example.invalid/secret', 500, 'secret', {}, io.BytesIO(b'{"code":0}'))
        with patch.dict(os.environ, FEISHU_WEBHOOK_URL='https://open.feishu.cn/secret'):
            for main in (app.main, feishu_send.main):
                code, _, err = invoke(main, ['--state', str(self.path)], self.data)
                self.assertEqual(code, 1)
                self.assertIn('500', err)
                self.assertNotIn('secret', err)
                self.assertFalse(self.path.exists())

    def test_missing_token_and_webhook_false_code(self):
        with patch.object(app, 'call', return_value={'code': 0}) as call:
            self.assertEqual(invoke(app.main, ['--state', str(self.path)], self.data)[0], 1)
            call.assert_called_once()
        self.http.side_effect = [io.BytesIO(b'{"code":false}')]
        with patch.dict(os.environ, FEISHU_WEBHOOK_URL='https://open.feishu.cn/mock'):
            self.assertEqual(invoke(feishu_send.main, ['--state', str(self.path)], self.data)[0], 1)
        self.assertFalse(self.path.exists())

    def test_invalid_callback_never_commits(self):
        with self.assertRaises(ValueError):
            hook_filter.process(self.data, self.path, False, lambda payload: None)
        self.assertFalse(self.path.exists())

    def test_remote_text_entry_runs_without_installed_project(self):
        with patch.dict(os.environ, ALT_DETECTOR_CHAT_ID='test'), \
                patch.object(run_scan, 'ssh', return_value=subprocess.CompletedProcess([], 0, 'sent', '')) as ssh:
            run_scan.send('预览')
        command, text, timeout = ssh.call_args.args
        argv = shlex.split(command)
        self.assertEqual((argv[-1], timeout), ('--send-text', 55))
        result = subprocess.run([sys.executable, '-I', *argv[argv.index('-c'):], '--dry-run'],
                                input=text, capture_output=True, text=True, cwd=self.path.parent, check=True)
        self.assertEqual(result.stdout.strip(), '预览')


class RunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.args = ['--state-dir', tmp.name]
        self.last = self.state / 'last_boundary'
        self.seen = self.state / 'seen.json'
        self.log = self.state / 'signal_log.jsonl'
        self.pending = self.state / 'pending.json'
        self.boundary = 1997874
        self.now = self.boundary * 900 + 60
        self.clock = self.enterContext(patch('time.time', return_value=self.now))
        self.enterContext(patch.dict(os.environ, ALT_DETECTOR_CHAT_ID='test', HATCH_HOOK_DRY_RUN='0'))
        self.ssh = self.enterContext(patch.object(run_scan, 'ssh', side_effect=AssertionError('network')))
        self.data = dict(universe=6, scanned=6, failed=0, errors=[], warnings=[],
                         scanned_at=dt.datetime.fromtimestamp(self.now, dt.timezone.utc).isoformat(),
                         signals=[dict(sample_signal(), symbol=str(n), score=n)
                                  for n in (59, 60, 70, 75, 80, 85)])

    def result(self, code=0, out='sent', err=''):
        return subprocess.CompletedProcess([], code, out, err)

    def scan(self, code=0):
        return self.result(code, json.dumps(self.data))

    def invoke_runner(self, *args):
        code, out, _ = invoke(run_scan.main, self.args + list(args), {})
        return code, json.loads(out)

    def test_dry_replay_and_input_guard(self):
        fixture = Path(__file__).with_name('scan-v2.json')
        if not fixture.exists():
            self.skipTest('local scan fixture not published')
        code, report = self.invoke_runner('--dry-run', '--input', str(fixture))
        self.assertEqual((code, len(report['new']), report['delivery']), (0, 1, 'preview'))
        with self.assertRaises(SystemExit):
            self.invoke_runner('--input', str(fixture))
        self.ssh.assert_not_called()
        self.assertEqual(list(self.state.iterdir()), [])

    def test_gap_log_cooldown_and_single_boundary(self):
        self.last.write_text(str(self.boundary - 4))
        self.ssh.side_effect = [self.scan(), self.result()]
        code, report = self.invoke_runner()
        self.assertEqual((code, report['delivery']), (0, 'sent'))
        self.assertEqual(report['gap'], dict(first=self.boundary-3, last=self.boundary-1, count=3))
        self.assertEqual([s['score'] for s in report['new']], [85, 80, 75])
        self.assertEqual([json.loads(x)['signal']['score'] for x in self.log.read_text().splitlines()],
                         [60, 70, 75, 80, 85])
        self.assertEqual(int(self.last.read_text()), self.boundary)
        self.assertEqual(len(json.loads(self.seen.read_text())), 3)
        self.assertEqual(self.invoke_runner()[1]['status'], 'already_done')
        self.assertEqual(self.ssh.call_count, 2)
        self.assertIn('--min-score 60', self.ssh.call_args_list[0].args[0])
        self.assertEqual(json.loads((self.state / 'runs.jsonl').read_text()), report)

    def test_failed_send_replays_same_batch_once_and_redacts_stderr(self):
        self.ssh.side_effect = [self.scan(), self.result(1, '', 'secret\napp send failed: send code=99\n'),
                                self.result(0, ''), subprocess.TimeoutExpired('secret', 55), self.result()]
        for reason in ('code=99', 'no acknowledgement', 'TimeoutExpired'):
            code, report = self.invoke_runner()
            self.assertEqual((code, report['stage'], report['delivery']), (1, 'send', 'unconfirmed'))
            self.assertIn(reason, report['error'])
            self.assertNotIn('secret', str(report))
            self.assertFalse(self.last.exists() or self.seen.exists())
            self.assertTrue(self.pending.exists())
            self.assertEqual(len(report['new']), 3)
        code, report = self.invoke_runner()
        self.assertEqual((code, report['retry'], report['delivery']), (0, True, 'sent'))
        self.assertEqual(len(self.log.read_text().splitlines()), 5)
        self.assertFalse(self.pending.exists())

    def test_boundary_commit_failure_does_not_send_ranks_four_to_six(self):
        save = hook_filter.save_state
        def fail_boundary(path, value):
            if path == self.last:
                raise OSError('disk full')
            save(path, value)
        self.ssh.side_effect = [self.scan(), self.result()]
        with patch.object(hook_filter, 'save_state', side_effect=fail_boundary):
            code, report = self.invoke_runner()
        self.assertEqual((code, report['stage'], report['delivery']), (1, 'save_boundary', 'sent'))
        self.assertTrue(self.seen.exists())
        self.assertEqual(self.invoke_runner()[0], 0)
        self.assertEqual(self.ssh.call_count, 2)
        self.assertEqual(len(self.log.read_text().splitlines()), 5)

    def test_expired_pending_is_not_sent_as_current(self):
        self.ssh.side_effect = [self.scan(), self.result(1, '')]
        self.assertEqual(self.invoke_runner()[0], 1)
        self.clock.return_value += 900
        self.data.update(signals=[], scanned_at=dt.datetime.fromtimestamp(self.now+900, dt.timezone.utc).isoformat())
        self.ssh.side_effect = [self.scan()]
        code, report = self.invoke_runner()
        self.assertEqual((code, report['expired_pending'], report['new']), (0, self.boundary, []))
        self.assertFalse(self.seen.exists())

    def test_partial_scan_is_delivered_and_reported(self):
        self.data.update(scanned=5, failed=1, errors=[dict(error='timeout')])
        self.ssh.side_effect = [self.scan(1), self.result()]
        code, report = self.invoke_runner()
        self.assertEqual((code, report['status'], report['delivery']), (1, 'partial', 'sent'))
        self.assertTrue(self.seen.exists() and self.last.exists())

    def test_bad_scans_never_advance(self):
        self.ssh.side_effect = [self.result(255, '', 'ssh error'), self.result(0, '{'), self.scan(1),
                                self.result(0, json.dumps(dict(self.data, scanned_at='2000-01-01T00:00:00Z'))),
                                self.result(1, json.dumps(dict(self.data, scanned=0, failed=6))),
                                self.result(0, json.dumps(dict(self.data, scanned=4)))]
        for _ in range(6):
            code, report = self.invoke_runner()
            self.assertEqual((code, report['stage']), (1, 'scan'))
            self.assertFalse(self.last.exists() or self.log.exists() or self.seen.exists())

    def test_lock_and_corrupt_state_fail_closed(self):
        with (self.state / 'run.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.invoke_runner()[0], 1)
        for value in ('bad', 'null', str(self.boundary+1)):
            self.last.write_text(value)
            self.assertEqual(self.invoke_runner()[0], 1)
            self.assertEqual(self.last.read_text(), value)
        self.ssh.assert_not_called()

    def test_signal_log_failure_and_partial_append_recovery(self):
        self.ssh.side_effect = [self.scan(), self.result()]
        append = run_scan.append
        def interrupt(path, content, offset=None):
            if path == self.log:
                path.write_bytes(content[:127])
                raise OSError('disk full')
            append(path, content, offset)
        with patch.object(run_scan, 'append', side_effect=interrupt):
            code, report = self.invoke_runner()
        self.assertEqual((code, report['stage']), (1, 'signal_log'))
        self.assertFalse(self.seen.exists() or self.last.exists())
        self.assertEqual(self.invoke_runner()[0], 0)
        self.assertEqual(len([json.loads(x) for x in self.log.read_text().splitlines()]), 5)


class WatchdogTests(unittest.TestCase):
    def test_missing_stale_future_pending_and_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            now = int(time.time())
            current = now // 900
            self.assertTrue(watchdog.check(state, now))
            last = state / 'last_boundary'
            for bad in ('bad', str(current-3), str(current+1)):
                last.write_text(bad)
                self.assertTrue(watchdog.check(state, now))
            last.write_text(str(current))
            self.assertFalse(watchdog.check(state, now))
            os.utime(last, (now-1801, now-1801))
            self.assertIn('stale_boundary', watchdog.check(state, now))
            os.utime(last, (now, now))
            log = state / 'hook.jsonl'
            log.write_text(json.dumps(dict(started_at_ms=now*1000, outcome='admission_refused'))
                           + '\n{"dry_run":true}\n')
            self.assertIn('admission_refused', watchdog.check(state, now, log))
            (state / 'pending.json').touch()
            self.assertIn('pending_scan_or_delivery', watchdog.check(state, now))


if __name__ == '__main__':
    unittest.main()

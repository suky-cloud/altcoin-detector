import io
import json
import os
import tempfile
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

import detector
import feishu_send
import hook_filter


def candle(i, o=100, h=101, l=99, c=100, v=100):
    return {'time': i*900000, 'close_time': (i+1)*900000-1, 'open': o, 'high': h, 'low': l, 'close': c, 'volume': v}


def hourly():
    return [candle(i, 99, 101, 98, 100) for i in range(60)]


TICKER = {'quoteVolume': '100000000', 'priceChangePercent': '5'}


class FundingTests(unittest.TestCase):
    def test_bulk_mapping_and_invalid_records(self):
        rows = [{'symbol': 'A', 'lastFundingRate': '0.0001', 'nextFundingTime': 1704067200000},
                {'symbol': 'B', 'lastFundingRate': 'NaN', 'nextFundingTime': 1},
                {'symbol': 'C', 'lastFundingRate': '0.1', 'nextFundingTime': 0}, None]
        self.assertEqual(detector.funding_map(rows), {'A': (0.0001, '2024-01-01T00:00:00+00:00')})
        with self.assertRaises(ValueError):
            detector.funding_map({})

    def test_thresholds_and_payment_direction(self):
        for rate, side, expected, phrase in [
            (0.000499, 'long', None, None), (0.0005, 'long', '偏高', '你在付费'),
            (0.001, 'short', '极高', '你在收费'), (-0.0005, 'short', '偏高', '你在付费'),
            (-0.001, 'long', '极高', '你在收费')]:
            s = {'symbol': 'A', 'side': side, 'risk': 'high', 'reasons': []}
            detector.apply_funding(s, {'A': (rate, '2024-01-01T00:00:00+00:00')})
            self.assertAlmostEqual(s['funding_rate_pct'], rate * 100)
            if expected:
                warning = next(reason for reason in s['reasons'] if expected in reason)
                self.assertIn(phrase, warning)
                self.assertIn('多头付费' if rate > 0 else '空头付费', warning)
            else:
                self.assertEqual(s['funding_adj'], -2)
            if abs(rate) >= 0.001:
                self.assertIn('high；高风险提示', s['risk'])
            else:
                self.assertEqual(s['risk'], 'high')

    def test_score_adjustments_and_caps(self):
        for side, sign in (('long', 1), ('short', -1)):
            for magnitude, paying_adj, receiving_adj in (
                    (0, 0, 0), (0.0002999, 0, 0), (0.0003, -2, 0),
                    (0.0004999, -2, 0), (0.0005, -5, 2),
                    (0.0009999, -5, 2), (0.001, -10, 3)):
                for direction, expected in ((1, paying_adj), (-1, receiving_adj)):
                    with self.subTest(side=side, magnitude=magnitude, direction=direction):
                        signal = dict(symbol='A', side=side, score=80, raw_score=80,
                                      score_cap=100, reasons=[], score_breakdown={})
                        detector.apply_regime(signal, 'bullish')
                        detector.apply_funding(signal, {'A': (sign * direction * magnitude, None)})
                        self.assertEqual(signal['funding_adj'], expected)
                        self.assertEqual(signal['score_breakdown']['funding'], expected)
                        self.assertEqual(signal['score'], 80 + signal['regime_adj'] + expected)
                        if expected:
                            self.assertTrue(any(f'分数调整 {expected:+d}' in r for r in signal['reasons']))
        for cap in (69, 74):
            signal = dict(symbol='A', side='long', score=cap, raw_score=90,
                          score_cap=cap, reasons=[])
            detector.apply_regime(signal, 'bullish')
            detector.apply_funding(signal, {'A': (-0.001, None)})
            self.assertEqual(signal['score'], cap)
        signal = dict(symbol='A', side='long', score=3, raw_score=3, score_cap=100, reasons=[])
        detector.apply_regime(signal, 'neutral')
        detector.apply_funding(signal, {'A': (0.001, None)})
        self.assertEqual(signal['score'], 0)
        detector.apply_funding(signal, {})
        self.assertEqual((signal['funding_adj'], signal['score_breakdown']['funding'], signal['score']), (0, 0, 3))

    def test_scan_funding_failure_and_rate_limit(self):
        signal = {'symbol': 'A', 'side': 'long', 'score': 80}
        for failure in (TimeoutError(), detector.RateLimited()):
            calls = []
            def request(path, params=None):
                calls.append(path)
                if path == '/fapi/v1/premiumIndex':
                    raise failure
                return [dict(TICKER, symbol='A')]
            out = io.StringIO()
            with patch.object(detector, 'request', side_effect=request), \
                    patch.object(detector, 'market_regime', return_value='neutral'), \
                    patch.object(detector, 'scan_symbol', return_value=[signal.copy()]) as scan, \
                    redirect_stdout(out):
                status = detector.main(['--symbols', 'A'])
            result = json.loads(out.getvalue())
            self.assertEqual(calls.count('/fapi/v1/premiumIndex'), 1)
            if isinstance(failure, detector.RateLimited):
                self.assertEqual((status, result['failed']), (1, 1))
                self.assertIn({'error': 'rate_limited'}, result['errors'])
                scan.assert_not_called()
            else:
                self.assertEqual(status, 0)
                self.assertIsNone(result['signals'][0]['funding_rate'])
                self.assertIsNone(result['signals'][0]['funding_rate_pct'])
                self.assertIsNone(result['signals'][0]['next_funding_time'])

    def test_reminder_and_filter(self):
        s = sample_signal()
        s.update(funding_rate=-0.0005, funding_rate_pct=-0.05,
                 next_funding_time='2024-01-01T00:00:00+00:00')
        filtered = hook_filter.select_signals([s], {}, 10000)[0]
        self.assertEqual(filtered['funding_rate'], -0.0005)
        self.assertIn('资金费率 -0.05%/8h（空头付费），下次结算时间（北京时间 08:00）',
                      feishu_send.format_signal(filtered))
        self.assertIn('资金费率：无数据', feishu_send.format_signal(sample_signal()))


class DetectorTests(unittest.TestCase):
    def test_timeframe_risk_parameters_and_structure_selection(self):
        rows = [candle(i) for i in range(60)]
        for timeframe, buffer, default, lower, upper, target in (
                ('1h', 0.75, 1.8, 1.4, 2.5, 3.0),
                ('15m', 0.5, 1.5, 1.2, 2.0, 2.5)):
            for long in (True, False):
                direction = 1 if long else -1
                r = buffer * 4
                def signal(multiples, **kwargs):
                    levels = [(i, 100 + direction * multiple * r)
                              for i, multiple in enumerate(multiples)]
                    with patch.object(detector, 'atr', return_value=4), \
                            patch.object(detector, 'swings', return_value=levels):
                        return detector.make_signal('TESTUSDT', 'test', long, rows, hourly(),
                                                    TICKER, 100, 3, 1, True,
                                                    timeframe=timeframe, **kwargs)
                with self.subTest(timeframe=timeframe, long=long):
                    s = signal([])
                    self.assertAlmostEqual(s['stop'], 100 - direction * r)
                    self.assertAlmostEqual(s['tp1'], 100 + direction * default * r)
                    self.assertAlmostEqual(s['tp2'], 100 + direction * target * r)
                    self.assertEqual(any('长线档止盈止损已放大' in x for x in s['reasons']),
                                     timeframe == '1h')
                    s = signal([upper + 0.01, lower - 0.01, upper, lower + 0.01])
                    self.assertAlmostEqual(s['tp1'], 100 + direction * (lower + 0.01) * r)
                    s = signal([upper])
                    self.assertAlmostEqual(s['tp1'], 100 + direction * upper * r)
                    s = signal([lower - 0.01, upper + 0.01])
                    self.assertAlmostEqual(s['tp1'], 100 + direction * default * r)
                    s = signal([], stop_override=100 - direction * 1.5)
                    self.assertAlmostEqual(s['stop'], 100 - direction * 1.5)
                    self.assertIsNone(signal([], stop_override=100))

    def test_breakout_long(self):
        rows = [candle(i) for i in range(100)]
        rows[70]['high'] = 102
        rows[85]['high'] = 102.1
        rows[-2] = candle(98, 101.5, 103, 101, 102.4, 150)
        rows[-1] = candle(99, 102.4, 103.4, 102, 102.8, 120)
        signals = detector.detect('TESTUSDT', rows, hourly(), TICKER)
        signal = next(s for s in signals if s['type'] == 'breakout_long')
        self.assertGreaterEqual(signal['vol_ratio'], 1.3)
        self.assertEqual(signal['side'], 'long')
        self.assertEqual(signal['score'], max(0, min(100, sum(signal['score_breakdown'].values()))))

    def test_stale_breakout_not_reported(self):
        rows = [candle(i) for i in range(100)]
        rows[70]['high'] = 102
        rows[85]['high'] = 102.1
        rows[-3] = candle(97, 101.8, 102.6, 101.5, 102.3, 150)
        rows[-2] = candle(98, 102.3, 103, 102, 102.6, 150)
        rows[-1] = candle(99, 102.6, 103.4, 102.2, 103.0, 120)
        kinds = [s['type'] for s in detector.detect('TESTUSDT', rows, hourly(), TICKER)]
        self.assertNotIn('breakout_long', kinds)

    def test_support_bounce_long(self):
        rows = [candle(i, 102, 103, 101.5, 102.5) for i in range(100)]
        rows[70]['low'] = 98
        rows[85]['low'] = 99
        rows[-1] = candle(99, 100, 101.5, 99.9, 101, 120)
        signals = detector.detect('TESTUSDT', rows, hourly(), TICKER)
        self.assertIn('support_bounce_long', [s['type'] for s in signals])

    def test_contested_range_support_and_leverage(self):
        rows = []
        for i in range(100):
            if i % 2:
                rows.append(candle(i, 100.4, 101, 99.4, 99.9))
            else:
                rows.append(candle(i, 99.9, 100.8, 99.3, 100.4))
        for idx in (60, 75, 90):
            rows[idx]['low'] = 98.0
        rows[-1] = candle(99, 99.0, 99.9, 97.6, 99.6, 150)
        signals = detector.detect('TESTUSDT', rows, hourly(), TICKER)
        kinds = [s['type'] for s in signals]
        self.assertTrue('range_support_long' in kinds or 'false_break_long' in kinds, kinds)
        sig = signals[0]
        self.assertGreaterEqual(sig['recommended']['leverage'], 1)
        self.assertLessEqual(sig['recommended']['leverage'], 10)
        self.assertIn('tp1', sig['pnl_10u_margin_10x'])


    def test_long_trend_breakout_and_period_label(self):
        rows = [candle(i) for i in range(100)]
        rows[70]['high'], rows[85]['high'] = 102, 102.1
        rows[-2] = candle(98, 101.5, 103, 101, 102.4, 150)
        rows[-1] = candle(99, 102.4, 103.4, 102, 102.8, 120)
        signal = next(s for s in detector.detect('TESTUSDT', rows, hourly(), TICKER, timeframe='1h')
                      if s['type'] == 'breakout_long')
        self.assertEqual(signal['timeframe'], '1h')
        self.assertIn('4小时趋势对齐', signal['reasons'])
        self.assertIn('trend_4h', signal['score_breakdown'])
        self.assertIn('长趋势 1h', feishu_send.format_signal(signal))

    def test_exhaustion_uses_four_hour_window(self):
        rows = [candle(i) for i in range(100)]
        rows[60]['high'], rows[85]['high'] = 105, 103
        rows[-17] = candle(83, 70, 71, 69, 70)
        rows[-1] = candle(99, 100, 101, 98, 99, 120)
        kinds = lambda: [s['type'] for s in detector.detect('TESTUSDT', rows, hourly(), TICKER, timeframe='1h')]
        self.assertNotIn('pump_exhaustion_short', kinds())
        rows[-5] = candle(95, 70, 71, 69, 70)
        rows[-1] = candle(99, 100, 101, 96, 97, 120)
        self.assertIn('pump_exhaustion_short', kinds())

    def test_no_signal(self):
        rows = [candle(i) for i in range(100)]
        self.assertEqual(detector.detect('TESTUSDT', rows, hourly(), TICKER), [])

    def test_unclosed_candle_is_excluded(self):
        rows = [[0, '100', '101', '99', '100', '100', 899999],
                [900000, '100', '200', '99', '190', '1000', 1799999]]
        closed = detector.closed_klines(rows, now_ms=1000000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[-1]['close'], 100)
        with patch.object(detector, 'request', side_effect=[rows, rows, rows]), patch.object(detector.time, 'time', return_value=1000):
            with self.assertRaises(ValueError):
                detector.scan_symbol('TESTUSDT', TICKER)

    def test_rate_limit_stops_following_requests(self):
        detector.STOP.set()
        try:
            with patch.object(detector.urllib.request, 'urlopen') as call:
                with self.assertRaises(detector.RateLimited):
                    detector.request('/fapi/v1/klines')
                call.assert_not_called()
        finally:
            detector.STOP.clear()

    def test_universe_filters_and_ranks(self):
        info = {'symbols': [dict(symbol=s+'USDT', baseAsset=s, quoteAsset='USDT', contractType='PERPETUAL', status='TRADING') for s in ('BTC', 'USDC', 'COIN', 'MOVE', 'COINUP')]}
        tickers = [dict(symbol=s+'USDT', quoteVolume=str(v), priceChangePercent=str(p)) for s, v, p in [('BTC', 100000000, 1), ('USDC', 90000000, 1), ('COIN', 6000000, 1), ('MOVE', 4000000, 50), ('COINUP', 8000000, 1)]]
        self.assertEqual(detector.universe(info, tickers), ['BTCUSDT', 'COINUSDT', 'MOVEUSDT'])


def mirrored(rows):
    return [candle(i, 200-x['open'], 200-x['low'], 200-x['high'], 200-x['close'], x['volume'])
            for i, x in enumerate(rows)]


def range_rows():
    rows = [candle(i, 100.4, 101, 99.4, 99.9) if i % 2
            else candle(i, 99.9, 100.8, 99.3, 100.4) for i in range(100)]
    for i in (60, 75, 90):
        rows[i]['low'] = 98
    rows[-1] = candle(99, 98.3, 99.7, 98, 99.2, 150)
    return rows


def sample_signal(long=True, level=100, touches=3, ratio=3, rows=None, hours=None,
                  ticker=TICKER, **kw):
    rows = rows or [candle(i, 98.4, 100, 98, 100) for i in range(100)]
    return detector.make_signal('TESTUSDT', 'breakout_long' if long else 'breakdown_short',
                                long, rows, hours or hourly(), ticker,
                                level, touches, ratio, True, **kw)


class PatternTests(unittest.TestCase):
    def kinds(self, rows):
        return {s['type'] for s in detector.detect('TESTUSDT', rows, hourly(), TICKER)}

    def test_short_break_and_trend_line(self):
        rows = [candle(i) for i in range(100)]
        rows[70]['high'] = rows[85]['high'] = 102
        rows[-2] = candle(98, 101, 103, 101, 102.4, 130)
        rows[-1] = candle(99, 102.4, 103.4, 102, 102.8)
        self.assertIn('breakdown_short', self.kinds(mirrored(rows)))
        rows[-2]['volume'] = 129
        self.assertNotIn('breakdown_short', self.kinds(mirrored(rows)))
        rows = [candle(i, 102, 103, 101.5, 102.5) for i in range(100)]
        rows[70]['low'], rows[85]['low'] = 98, 99
        rows[-1] = candle(99, 100, 101.5, 99.9, 101, 120)
        self.assertIn('resistance_reject_short', self.kinds(mirrored(rows)))

    def test_range_both_directions_and_distant_cluster(self):
        rows = range_rows()
        for i in (10, 20, 30, 40):
            rows[i]['low'] = 90
        self.assertIn('range_support_long', self.kinds(rows))
        self.assertIn('range_resistance_short', self.kinds(mirrored(rows)))

    def test_doji_does_not_count_as_bearish(self):
        rows = range_rows()
        for i, sign in enumerate('++0+0++----+', 88):
            rows[i] = candle(i, c=100 + {'+': .5, '-': -.5, '0': 0}[sign])
        rows[90]['low'] = 98
        rows[-1] = candle(99, 98.3, 99.7, 98, 99.2, 150)
        self.assertNotIn('range_support_long', self.kinds(rows))

    def test_false_break_stops_outside_wicks(self):
        rows = range_rows()
        rows[-1] = candle(99, 99, 99.9, 97, 99.6, 150)
        for data, kind, sign, wick in [(rows, 'false_break_long', -1, 97),
                                      (mirrored(rows), 'false_break_short', 1, 103)]:
            signals = detector.detect('TESTUSDT', data, hourly(), TICKER)
            s = next(s for s in signals if s['type'] == kind)
            self.assertAlmostEqual(s['stop'], wick + sign * .2 * s['atr'])

    def test_exhaustion_is_high_risk(self):
        rows = [candle(i) for i in range(100)]
        rows[60]['high'], rows[85]['high'] = 105, 103
        rows[-1] = candle(99, 100, 101, 98, 99, 120)
        ticker = dict(TICKER, priceChangePercent='50')
        signals = detector.detect('TESTUSDT', rows, hourly(), ticker)
        s = next(s for s in signals if s['type'] == 'pump_exhaustion_short')
        self.assertEqual(s['risk'], 'high')
        self.assertIn('只观察', s['note'])
        self.assertNotIn('pump_exhaustion_short', self.kinds(rows))

    def test_level_rechecks_after_averaging_and_96_bar_cutoff(self):
        points = [(i, v) for i, v in enumerate([99.5, 100, 100.5, 100.5, 100.5], 10)]
        levels = list(detector.horizontal_levels(points, 100, 1))
        self.assertIn((4, 100.375), levels)
        self.assertLess(max(n for n, _ in levels), 5)
        self.assertEqual(list(detector.horizontal_levels([(3, 99), (4, 99)], 100, 1)), [])

    def test_swings_need_two_strict_neighbors_on_each_side(self):
        rows = [candle(i) for i in range(5)]
        rows[2]['high'] = 102
        self.assertEqual(detector.swings(rows[:-1], 'high'), [])
        self.assertEqual(detector.swings(rows, 'high'), [(2, 102)])
        rows[-1]['high'] = 102
        self.assertEqual(detector.swings(rows, 'high'), [])


class RegimeTests(unittest.TestCase):
    def test_adjustments_and_caps(self):
        for regime, side, adjustment in [('bearish', 'short', 4), ('bearish', 'long', -6),
                                         ('bullish', 'long', 4), ('bullish', 'short', -6),
                                         ('neutral', 'long', 0), ('neutral', 'short', 0)]:
            signal = dict(side=side, score=80, raw_score=80, score_cap=100, reasons=[])
            detector.apply_regime(signal, regime)
            self.assertEqual((signal['score'], signal['regime_adj'], signal['regime']),
                             (80 + adjustment, adjustment, regime))
            self.assertTrue(signal['reasons'])
        signal = dict(side='short', score=69, raw_score=80, score_cap=69, reasons=[])
        self.assertEqual(detector.apply_regime(signal, 'bearish')['score'], 69)

    def test_market_agreement_and_missing_data(self):
        down = [candle(i, o=150-i*.5, h=151-i*.5, l=149-i*.5, c=150-i*.5) for i in range(80)]
        for i in (55, 70):
            down[i]['high'] += 4
            down[i]['low'] -= 4
        up = mirrored(down)
        for inputs, expected in [([down, down], 'bearish'), ([up, up], 'bullish'),
                                 ([down, up], 'neutral'), ([down, []], 'neutral'),
                                 ([[], down], 'neutral')]:
            with patch.object(detector, 'request', side_effect=inputs), \
                    patch.object(detector, 'closed_klines', side_effect=lambda rows, cutoff, interval: rows):
                self.assertEqual(detector.market_regime(123), expected)
        with patch.object(detector, 'request', side_effect=TimeoutError):
            self.assertEqual(detector.market_regime(123), 'neutral')

    def test_reminder_preserves_and_displays_regime(self):
        signal = detector.apply_regime(sample_signal(long=False), 'bearish')
        filtered = hook_filter.select_signals([signal], {}, 100)
        self.assertEqual(filtered[0]['regime'], 'bearish')
        self.assertEqual(filtered[0]['regime_adj'], 4)
        self.assertIn('大趋势：偏空', feishu_send.format_signal(filtered[0]))


class ScoreAndRiskTests(unittest.TestCase):
    def test_overheat_penalty_boundary(self):
        for long, sign in [(True, 1), (False, -1)]:
            for change, expected in [(30, 0), (30.01, -15), (-31, 0)]:
                ticker = dict(TICKER, priceChangePercent=sign*change)
                sig = sample_signal(long=long, ticker=ticker)
                self.assertEqual(sig['score_breakdown']['overheat_penalty'], expected)

    def test_gates_are_explainable_and_soft_mode_is_distinct(self):
        weak = sample_signal(touches=2, ratio=1.79)
        self.assertGreater(weak['raw_score'], 74)
        self.assertEqual(weak['raw_score'], sum(weak['score_breakdown'].values()))
        self.assertEqual((weak['score'], weak['score_cap']), (74, 74))
        self.assertGreaterEqual(sample_signal(touches=2, ratio=1.8)['score'], 75)
        down = [candle(i, c=150-i) for i in range(60)]
        hard = sample_signal(hours=down, touches=6)
        soft = sample_signal(hours=down, touches=6, trend_mode='soft')
        self.assertEqual(hard['score'], 69)
        self.assertEqual(soft['score_breakdown']['trend_1h'], 10)
        self.assertGreater(soft['score'], 69)

    def test_structure_must_precede_tp2(self):
        for long in (True, False):
            for distance, expected in [(1.3, 1.3), (2.5, 1.5), (2.7, 1.5)]:
                rows = [candle(i) for i in range(100)]
                if long:
                    rows[60]['high'] = 100 + distance
                else:
                    rows[60]['low'] = 100 - distance
                sig = sample_signal(long=long, rows=rows)
                self.assertAlmostEqual(sig['rr_tp1'], expected)
                self.assertGreater(sig['recommended']['tp2'], sig['recommended']['tp1'])

    def test_wrong_side_stop_invalidates_entire_zone(self):
        for long, stop in [(True, 99.5), (False, 100.5)]:
            self.assertIsNone(sample_signal(long=long, level=99 if long else 101, stop_override=stop))
        self.assertIsNone(sample_signal(stop_override=0))
        self.assertIsNone(sample_signal(long=False, stop_override=145))

    def test_net_fee_budget_and_breakeven_both_directions(self):
        for sign in (1, -1):
            fixed, rec = detector.scenarios(100, 100-sign, 100+1.5*sign, 100+2.5*sign, sign)
            self.assertAlmostEqual(fixed['stop'], -1 - .0005*(200-sign))
            self.assertAlmostEqual(fixed['tp1'], 1.5 - .0005*(200+1.5*sign))
            p = fixed['breakeven_winrate_tp1']
            self.assertAlmostEqual(p*fixed['tp1'] + (1-p)*fixed['stop'], 0)
            self.assertEqual(rec['leverage'], 9)
            self.assertAlmostEqual(rec['stop'], .9*fixed['stop'])
            self.assertGreaterEqual(rec['stop'], -1)

    def test_over_budget_and_unprofitable_tp1_display(self):
        wide = sample_signal(stop_override=88)
        self.assertTrue(wide['recommended']['over_budget'])
        self.assertIn('超预算', feishu_send.format_signal(wide))
        tight = sample_signal(stop_override=99.99)
        self.assertEqual(tight['recommended']['leverage'], 10)
        self.assertIsNone(tight['pnl_10u_margin_10x']['breakeven_winrate_tp1'])
        self.assertIn('不适用', feishu_send.format_signal(tight))


class ScanTests(unittest.TestCase):
    def tearDown(self):
        detector.STOP.clear()

    def test_universe_liquid_then_absolute_movers(self):
        symbols = [f'X{i}USDT' for i in range(90)]
        info = {'symbols': [dict(symbol=s, baseAsset=s[:-4], quoteAsset='USDT',
                                 contractType='PERPETUAL', status='TRADING') for s in symbols]}
        tickers = [dict(symbol=s, quoteVolume=6000000-i if i < 60 else 3000000,
                        priceChangePercent=-i) for i, s in enumerate(symbols)]
        self.assertEqual(detector.universe(info, tickers, 100), symbols[:60]+symbols[89:59:-1])

    def test_shared_cutoff_before_first_request_even_if_hour_rolls(self):
        cutoff = 244 * 3600
        def rows(n, interval):
            end = cutoff * 1000 // interval
            return [[i*interval, 100, 101, 99, 100, 50, (i+1)*interval-1] for i in range(end-n, end)]
        m15, h1, h4 = rows(220, 900000), rows(120, 3600000), rows(61, 14400000)
        m15[-1][2] = h1[-1][2] = h4[-1][2] = 500
        clock = [cutoff-.1]

        def request(path, params):
            clock[0] += .2
            return {'15m': m15, '1h': h1, '4h': h4}[params['interval']]

        with patch.object(detector, 'request', request), patch.object(detector.time, 'time', lambda: clock[0]), \
                patch.object(detector, 'detect', return_value=[]) as detect:
            detector.scan_symbol('TESTUSDT', TICKER)
        _, candles, hours, _ = detect.call_args_list[0].args
        _, long_candles, trend, _ = detect.call_args_list[1].args
        self.assertEqual((len(candles), len(hours), len(trend)), (219, 119, 60))
        self.assertEqual(long_candles, hours)
        self.assertEqual(detect.call_args_list[1].kwargs['timeframe'], '1h')
        self.assertEqual(candles[-1]['high'], 101)
        self.assertEqual(hours[-1]['high'], 101)

    def test_close_boundary_and_bad_data(self):
        one = [0, 100, 101, 99, 100, 10, 999]
        self.assertFalse(detector.closed_klines([one], 999))
        self.assertEqual(len(detector.closed_klines([one], 1000, 1000)), 1)
        for rows in ([one], [one, one], [one, [2000, 100, 101, 99, 100, 10, 2999]]):
            with self.assertRaises(ValueError):
                detector.closed_klines(rows, 3000, 1000)
        for idx, val in [(4, 'NaN'), (1, 0), (2, 98), (5, -1), (5, 'inf')]:
            bad = one.copy()
            bad[idx] = val
            with self.assertRaises(ValueError):
                detector.closed_klines([bad], 1000)

    def test_actual_http_error_path_sets_stop(self):
        for code in (429, 418):
            detector.STOP.clear()
            exc = urllib.error.HTTPError('https://example.invalid/', code, 'limit', {}, None)
            with patch.object(detector.urllib.request, 'urlopen', side_effect=exc) as call:
                for _ in range(2):
                    with self.assertRaises(detector.RateLimited):
                        detector.request('/test')
                self.assertEqual(call.call_count, 1)

    def run_scan(self, symbols, request):
        out = io.StringIO()
        with patch.object(detector, 'request', request), redirect_stdout(out):
            status = detector.main(['--symbols', ','.join(symbols)])
        return status, json.loads(out.getvalue())

    def test_rate_limit_counts_cancelled_symbols_once(self):
        symbols = [f'S{i}' for i in range(50)]

        def request(path, params=None):
            if not params:
                return [dict(TICKER, symbol=s) for s in symbols]
            detector.STOP.set()
            raise detector.RateLimited()

        status, result = self.run_scan(symbols, request)
        self.assertEqual(status, 1)
        self.assertEqual(result['failed'], len(symbols))
        self.assertEqual(result['errors'], [{'error': 'rate_limited'}])

    def test_malformed_and_missing_ticker_are_local_failures(self):
        def request(path, params=None):
            if not params:
                return [dict(TICKER, symbol='A', quoteVolume='NaN'), dict(TICKER, symbol='B')]
            raise TimeoutError('timeout')

        status, result = self.run_scan(['A', 'B', 'C'], request)
        self.assertEqual((status, result['failed']), (1, 3))
        errors = {err['symbol']: err['error'] for err in result['errors']}
        self.assertEqual(errors['B'], 'timeout')
        for sym in ('A', 'C'):
            self.assertIn('ticker', errors[sym])


    def test_each_timeframe_keeps_best_signal(self):
        signals = [dict(symbol='A', timeframe=period, score=score)
                   for period, score in [('15m', 72), ('15m', 75), ('1h', 74)]]
        with patch.object(detector, 'scan_symbol', return_value=signals):
            status, result = self.run_scan(['A'], lambda path: [dict(TICKER, symbol='A')])
        self.assertEqual(status, 0)
        self.assertEqual([(s['timeframe'], s['score']) for s in result['signals']],
                         [('15m', 75), ('1h', 74)])

    def test_threshold_best_per_symbol_and_stable_ties(self):
        symbols = ['C', 'B', 'A', 'D', 'D']
        tickers = [dict(TICKER, symbol=s) for s in symbols]

        def scan(symbol, ticker, cutoff):
            return [dict(symbol=symbol, score=n) for n in (45, dict(A=70, B=70, C=69, D=75)[symbol])]

        with patch.object(detector, 'scan_symbol', scan):
            status, result = self.run_scan(symbols, lambda path: tickers)
        self.assertEqual((status, result['scanned']), (0, 4))
        self.assertEqual([s['symbol'] for s in result['signals']], ['D', 'A', 'B'])


class ReminderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'seen.json'
        self.data = {'signals': [sample_signal()]}

    def test_cooldown_threshold_and_backfill(self):
        seen = {s+'|t': {'ts': 1, 'score': 70} for s in 'ABC'}
        signals = [dict(symbol=s, type='t', score=95-i, quote_volume_24h=60_000_000) for i, s in enumerate('ABCDEFG')]
        self.assertEqual([s['symbol'] for s in hook_filter.select_signals(signals, seen, 21600)],
                         list('DEF'))
        self.assertNotIn('G|t', seen)
        signals = [dict(symbol='A', type=t, score=n, quote_volume_24h=60_000_000) for t, n in [('t', 75), ('u', 80), ('v', 74)]]
        self.assertEqual([s['type'] for s in hook_filter.select_signals(signals, seen, 21601)], ['u', 't'])


    def test_periods_have_independent_cooldowns_and_legacy_short_state(self):
        signals = [dict(sample_signal(), timeframe=period) for period in ('15m', '1h')]
        seen = {'TESTUSDT|breakout_long': {'ts': 100, 'score': 75}}
        selected = hook_filter.select_signals(signals, seen, 101)
        self.assertEqual([s['timeframe'] for s in selected], ['1h'])
        self.assertIn('TESTUSDT|breakout_long|1h', seen)
        self.assertEqual(hook_filter.select_signals(signals, seen, 102), [])
        seen = {}
        self.assertEqual(len(hook_filter.select_signals(signals, seen, 101)), 2)
        self.assertIn('TESTUSDT|breakout_long|15m', seen)

    def test_concurrent_filters_share_a_single_cooldown(self):
        emitted = []

        def emit(payload):
            emitted.extend(payload['new'])
            return 0

        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(hook_filter.process, self.data, self.path, False, emit)
                    for _ in range(4)]
            for job in jobs:
                self.assertEqual(job.result(), 0)
        self.assertEqual(len(emitted), 1)

    def test_dry_run_has_no_side_effects_and_displays_grades(self):
        self.data['signals'] = [dict(sample_signal(), score=n, symbol=str(n)) for n in (74, 75, 80)]
        out = io.StringIO()
        with patch('sys.stdin', io.StringIO(json.dumps(self.data))), redirect_stdout(out), \
                patch.object(feishu_send.urllib.request, 'urlopen') as send:
            self.assertEqual(feishu_send.main(['--dry-run', '--state', str(self.path)]), 0)
            send.assert_not_called()
        self.assertEqual(list(self.path.parent.iterdir()), [])
        self.assertIn('强信号 80分', out.getvalue())
        self.assertEqual(out.getvalue().count('观察级'), 0)
        self.assertNotIn('74分', out.getvalue())

    def test_state_only_committed_after_successful_delivery(self):
        def run():
            with patch('sys.stdin', io.StringIO(json.dumps(self.data))), redirect_stdout(io.StringIO()), \
                    redirect_stderr(io.StringIO()):
                return feishu_send.main(['--state', str(self.path)])

        with patch.dict(os.environ, FEISHU_WEBHOOK_URL='https://open.feishu.cn/mock'), \
                patch.object(feishu_send.urllib.request, 'urlopen') as send:
            send.side_effect = [TimeoutError(), io.BytesIO(b'bad'), io.BytesIO(b'{"code":1}'),
                                io.BytesIO(b'{"code":0}')]
            for _ in range(3):
                self.assertEqual(run(), 1)
                self.assertFalse(self.path.exists())
            self.assertEqual(run(), 0)
            self.assertIn('TESTUSDT|breakout_long|15m', json.loads(self.path.read_text()))
            self.assertEqual(run(), 0)
            self.assertEqual(send.call_count, 4)

    def test_corrupt_state_not_overwritten_or_sent(self):
        for text in ('{', '[]', '{"A":{"ts":"bad"}}'):
            self.path.write_text(text)
            with self.assertRaises(ValueError):
                hook_filter.process(self.data, self.path, False, lambda _: self.fail('unexpected delivery'))
            self.assertEqual(self.path.read_text(), text)

    def test_interrupted_replace_preserves_original(self):
        self.path.write_text('{}')
        with patch.object(hook_filter.os, 'replace', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                hook_filter.save_state(self.path, {'A': {'ts': 100}})
        self.assertEqual(self.path.read_text(), '{}')
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_partial_scan_errors_pass_through_filter(self):
        self.data.update(errors=[{'error': 'rate_limited'}], failed=2)
        out = io.StringIO()
        with patch('sys.stdin', io.StringIO(json.dumps(self.data))), redirect_stdout(out):
            self.assertEqual(hook_filter.main([str(self.path), '--dry-run']), 1)
        filtered = json.loads(out.getvalue())
        self.assertEqual(filtered['errors'], self.data['errors'])
        self.assertEqual(len(filtered['new']), 1)


if __name__ == '__main__':
    unittest.main()

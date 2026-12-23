import unittest
from unittest.mock import patch
import detector


def candle(i, o=100, h=101, l=99, c=100, v=100):
    return {'time': i*900000, 'close_time': (i+1)*900000-1, 'open': o, 'high': h, 'low': l, 'close': c, 'volume': v}


def hourly():
    return [candle(i, 99, 101, 98, 100) for i in range(60)]


TICKER = {'quoteVolume': '10000000', 'priceChangePercent': '5'}


class DetectorTests(unittest.TestCase):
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

    def test_no_signal(self):
        rows = [candle(i) for i in range(100)]
        self.assertEqual(detector.detect('TESTUSDT', rows, hourly(), TICKER), [])

    def test_unclosed_candle_is_excluded(self):
        rows = [[0, '100', '101', '99', '100', '100', 899999],
                [900000, '100', '200', '99', '190', '1000', 1799999]]
        closed = detector.closed_klines(rows, now_ms=1000000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[-1]['close'], 100)
        with patch.object(detector, 'request', side_effect=[rows, rows]), patch.object(detector.time, 'time', return_value=1000):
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
        self.assertEqual(detector.universe(info, tickers), ['COINUSDT', 'MOVEUSDT'])


if __name__ == '__main__':
    unittest.main()

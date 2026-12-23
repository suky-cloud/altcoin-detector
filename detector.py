#!/usr/bin/env python3
"""Public-market position monitor; all signals are observations, never orders."""
import argparse
import datetime as dt
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = 'https://fapi.binance.com'
STOP = threading.Event()


class RateLimited(Exception):
    pass


def request(path, params=None):
    if STOP.is_set():
        raise RateLimited()
    url = BASE + path + ('?' + urllib.parse.urlencode(params) if params else '')
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            STOP.set()
            raise RateLimited() from exc
        raise


def closed_klines(rows, now_ms=None):
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    return [dict(time=int(r[0]), open=float(r[1]), high=float(r[2]), low=float(r[3]),
                 close=float(r[4]), volume=float(r[5]), close_time=int(r[6]))
            for r in rows if int(r[6]) < now_ms]


def ema(values, period):
    value = values[0]
    alpha = 2 / (period + 1)
    for item in values[1:]:
        value += alpha * (item - value)
    return value


def atr(candles, period=14):
    ranges = [max(c['high'] - c['low'], abs(c['high'] - candles[i-1]['close']),
                  abs(c['low'] - candles[i-1]['close']))
              for i, c in enumerate(candles) if i]
    return sum(ranges[-period:]) / period if len(ranges) >= period else 0


def swings(candles, key):
    high = key == 'high'
    return [(i, c[key]) for i, c in enumerate(candles) if 2 <= i < len(candles)-2
            and all((c[key] > candles[j][key] if high else c[key] < candles[j][key])
                    for j in (i-2, i-1, i+1, i+2))]


def volume_ratio(candles, index=-1):
    i = index % len(candles)
    if i < 20:
        return 0
    mean = sum(c['volume'] for c in candles[i-20:i]) / 20
    return candles[i]['volume'] / mean if mean else 0


def trend_ok(hourly, long):
    closes = [c['close'] for c in hourly]
    if len(closes) < 50:
        return False
    e20, e50 = ema(closes, 20), ema(closes, 50)
    return closes[-1] >= e50 or e20 >= e50 if long else closes[-1] <= e50 or e20 <= e50


def make_signal(symbol, kind, long, candles, hourly, ticker, level, touches, ratio, quality, risk='normal', note=None, trend_mode='required', stop_override=None):
    c = candles[-1]
    a = atr(candles)
    price = c['close']
    change = float(ticker.get('priceChangePercent', 0))
    quote = float(ticker.get('quoteVolume', 0))
    distance = abs(price-level) / a
    aligned = trend_ok(hourly, long)
    span = max(c['high'] - c['low'], 1e-12)
    body_ratio = abs(c['close'] - c['open']) / span
    breakdown = {
        # Line quality and 1h trend dominate the ranking, per the owner's spec.
        'touches': min(20, 12 + max(0, touches-2)*2),
        'volume': min(15, round(max(0, ratio-0.5) * 7.5)),
        'trend_1h': 20 if aligned else (10 if trend_mode == 'soft' else 0),
        'freshness_distance': max(0, round(15 - min(distance, 1.5)*7)),
        'candle_quality': round(5 + 10 * body_ratio) if quality else 5,
        'liquidity': min(10, max(0, round(4 * math.log10(max(quote, 1)/1_000_000) + 3))),
        'overheat_penalty': -15 if (change > 30 if long else change < -30) else 0,
    }
    score = max(0, min(100, sum(breakdown.values())))
    if not aligned and trend_mode == 'required':
        # Trend-continuation positions must align with the 1h trend.
        # Contested/range positions (trend_mode='soft') may still qualify
        # on level quality and battle pattern alone.
        score = min(score, 69)
    if touches < 3 and not (ratio >= 1.8 and aligned):
        # Healthy-line gate: a line tested only twice needs strong volume
        # confirmation to reach the reminder threshold.
        score = min(score, 74)
    # Zone spans the level and the confirmed close; risk is measured from its midpoint.
    zone = sorted([level, price])
    entry = sum(zone)/2
    stop = stop_override if stop_override is not None else (level - 0.5*a if long else level + 0.5*a)
    r = abs(entry-stop)
    if r <= 0:
        return None
    direction = 1 if long else -1
    tp1, tp2 = entry + direction*1.5*r, entry + direction*2.5*r
    structures = swings(candles[:-1], 'high' if long else 'low')
    eligible = [v for _, v in structures if 1.2*r <= direction*(v-entry) <= 3*r]
    if eligible:
        tp1 = min(eligible, key=lambda v: direction*(v-entry))
    reasons = ['观察候选，需人工确认', f'测试或触线 {touches} 次', f'量比 {ratio:.2f}',
               '1小时趋势对齐' if aligned else ('震荡博弈位，不要求趋势对齐' if trend_mode == 'soft' else '1小时趋势未对齐')]
    if note:
        reasons.append(note)
    # 10U margin at 10x = 100U notional (the owner's sizing). Scenario P&L
    # net of ~0.05% taker fee each side; funding excluded. Score is not a
    # win probability, so no fabricated EV: report breakeven win rate.
    def pnl(margin, leverage, target):
        notional = margin * leverage
        gross = direction * (target - entry) / entry * notional
        fees = 0.0005 * notional * (1 + target / entry)
        return gross - fees
    pnl_tp1, pnl_tp2, pnl_stop = pnl(10, 10, tp1), pnl(10, 10, tp2), pnl(10, 10, stop)
    # Recommended leverage (cap 10x): size so a stop-out loses about 1U
    # (10% of the 10U margin), and keep the stop well inside liquidation.
    stop_dist = abs(entry - stop) / entry
    lev_by_risk = 1.0 / (10 * stop_dist) if stop_dist > 0 else 10
    lev = max(1, min(10, int(lev_by_risk)))
    rec = dict(leverage=lev, tp1=pnl(10, lev, tp1), tp2=pnl(10, lev, tp2),
               stop=pnl(10, lev, stop))
    breakeven = (-pnl_stop / (pnl_tp1 - pnl_stop)) if pnl_tp1 > pnl_stop else None
    result = dict(symbol=symbol, name=symbol[:-4] if symbol.endswith('USDT') else symbol,
                  pnl_10u_margin_10x=dict(tp1=pnl_tp1, tp2=pnl_tp2, stop=pnl_stop,
                                          breakeven_winrate_tp1=breakeven),
                  recommended=rec,
                  type=kind, side='long' if long else 'short', score=score,
                  entry_note='回踩入场区（位到现价之间），不追价' if distance > 0.3 else '现价附近入场区',
                  score_breakdown=breakdown, price=price, level=level, entry_zone=zone,
                  stop=stop, tp1=tp1, tp2=tp2, rr_tp1=abs(tp1-entry)/r, atr=a,
                  vol_ratio=ratio, change_24h_pct=change, quote_volume_24h=quote,
                  candle_time=dt.datetime.fromtimestamp(c['time']/1000, dt.timezone.utc).isoformat(),
                  reasons=reasons, invalidation='收盘跌破止损位，观察失效' if long else '收盘突破止损位，观察失效',
                  risk=risk, chart_url='https://www.binance.com/zh-CN/futures/'+symbol)
    if note:
        result['note'] = note
    return result


def detect(symbol, candles, hourly, ticker):
    if len(candles) < 50 or len(hourly) < 50:
        return []
    a = atr(candles)
    if a <= 0:
        return []
    c, prev = candles[-1], candles[-2]
    highs, lows = swings(candles, 'high'), swings(candles, 'low')
    signals = []
    for long, points, kind in [(True, highs, 'breakout_long'), (False, lows, 'breakdown_short')]:
        recent = [(i, v) for i, v in points if i >= len(candles)-96 and i < len(candles)-2]
        candidates = []
        for _, level in recent:
            group = [v for _, v in recent if abs(v-level) <= 0.5*a]
            if len(group) < 2:
                continue
            level = sum(group)/len(group)
            ratio = volume_ratio(candles, -2)
            valid = (prev['close'] > level and c['close'] > level and prev['close'] > prev['open'] and c['close'] > c['open']) if long else (prev['close'] < level and c['close'] < level and prev['close'] < prev['open'] and c['close'] < c['open'])
            if valid and ratio >= 1.3 and abs(c['close']-level) <= 1.2*a:
                candidates.append((abs(c['close']-level), level, len(group), ratio))
        if candidates:
            _, level, count, ratio = min(candidates)
            signals.append(make_signal(symbol, kind, long, candles, hourly, ticker, level, count, ratio, True))
    for long, points, kind in [(True, lows, 'support_bounce_long'), (False, highs, 'resistance_reject_short')]:
        if len(points) < 2:
            continue
        (i1, y1), (i2, y2) = points[-2:]
        if i2 < len(candles)-48 or i1 < len(candles)-120:
            continue  # stale anchors: the line no longer describes current structure
        slope = (y2-y1)/(i2-i1)
        if i2-i1 < 6 or not 0.02 <= (slope/a if long else -slope/a) <= 0.30:
            continue
        level = y2 + slope*(len(candles)-1-i2)
        touches = sum(abs(y-(y1+slope*(i-i1))) <= 0.35*a for i, y in points)
        span, body = c['high']-c['low'], abs(c['close']-c['open'])
        if long:
            valid = abs(c['low']-level) <= 0.35*a and 0.1*a <= c['close']-level <= a and c['close'] > c['open'] and (min(c['open'], c['close'])-c['low'] >= body*0.5 or c['close'] >= c['low']+span/2)
        else:
            valid = abs(c['high']-level) <= 0.35*a and 0.1*a <= level-c['close'] <= a and c['close'] < c['open'] and (c['high']-max(c['open'], c['close']) >= body*0.5 or c['close'] <= c['low']+span/2)
        if touches >= 2 and valid and trend_ok(hourly, long):
            signals.append(make_signal(symbol, kind, long, candles, hourly, ticker, level, touches, volume_ratio(candles), True))
    # Contested / range positions: mixed bullish-bearish candles battling at
    # a repeatedly tested level. No strong trend required; the opportunity
    # is the level quality plus a rejection or false-break candle.
    recent12 = candles[-12:]
    ups = sum(x['close'] > x['open'] for x in recent12)
    downs = sum(x['close'] < x['open'] for x in recent12)
    alternations = sum(1 for x, y in zip(recent12, recent12[1:])
                       if (x['close'] > x['open']) != (y['close'] > y['open']))
    battle = ups >= 4 and downs >= 4 and alternations >= 5
    span, body = c['high']-c['low'], abs(c['close']-c['open'])
    for long, points, range_kind, false_kind in [
            (True, lows, 'range_support_long', 'false_break_long'),
            (False, highs, 'range_resistance_short', 'false_break_short')]:
        recent = [(i, v) for i, v in points if i >= len(candles)-96 and i < len(candles)-2]
        best = None
        for _, level in recent:
            group = [v for _, v in recent if abs(v-level) <= 0.5*a]
            if len(group) >= 3:
                cand = (len(group), sum(group)/len(group))
                if best is None or cand[0] > best[0]:
                    best = cand
        if not best:
            continue
        count, level = best
        ratio_c = volume_ratio(candles)
        if long:
            rejection = (c['close'] > c['open'] and c['low'] <= level + 0.35*a
                         and level - 0.35*a <= c['close'] <= level + 0.9*a
                         and (min(c['open'], c['close'])-c['low'] >= body*0.5
                              or c['close'] >= c['low'] + span*0.6))
            engulf = (c['close'] > c['open'] and prev['close'] < prev['open']
                      and c['close'] >= prev['open'] and c['open'] <= prev['close']
                      and c['low'] <= level + 0.5*a)
            false_break = (c['low'] < level - 0.2*a and c['close'] > level
                           and min(c['open'], c['close'])-c['low'] >= span*0.4)
            stop_fb = c['low'] - 0.2*a
        else:
            rejection = (c['close'] < c['open'] and c['high'] >= level - 0.35*a
                         and level - 0.9*a <= c['close'] <= level + 0.35*a
                         and (c['high']-max(c['open'], c['close']) >= body*0.5
                              or c['close'] <= c['low'] + span*0.4))
            engulf = (c['close'] < c['open'] and prev['close'] > prev['open']
                      and c['close'] <= prev['open'] and c['open'] >= prev['close']
                      and c['high'] >= level - 0.5*a)
            false_break = (c['high'] > level + 0.2*a and c['close'] < level
                           and c['high']-max(c['open'], c['close']) >= span*0.4)
            stop_fb = c['high'] + 0.2*a
        if false_break and ratio_c >= 1.0:
            signals.append(make_signal(
                symbol, false_kind, long, candles, hourly, ticker, level, count,
                ratio_c, True, note='假突破收回，多空博弈位，止损放影线外',
                trend_mode='soft', stop_override=stop_fb))
        elif battle and (rejection or engulf):
            note = '震荡博弈位：阴阳交替、位被反复测试' + ('，吞没确认' if engulf else '，拒绝形态确认')
            signals.append(make_signal(
                symbol, range_kind, long, candles, hourly, ticker, level, count,
                ratio_c, True, note=note, trend_mode='soft'))
    ratio = volume_ratio(candles)
    change4h = (c['close']/candles[-17]['close']-1)*100 if len(candles) >= 17 and candles[-17]['close'] else 0
    if (change4h >= 25 or float(ticker.get('priceChangePercent', 0)) >= 50) and c['close'] < ema([x['close'] for x in candles], 20) and len(highs) >= 2 and highs[-1][1] < highs[-2][1] and ratio >= 1.2:
        signals.append(make_signal(symbol, 'pump_exhaustion_short', False, candles, hourly, ticker, highs[-1][1], 2, ratio, True, 'high', '不在上升区间接空，只观察等确认'))
    return [s for s in signals if s is not None]


def universe(info, tickers, top=80):
    excluded = {'BTCUSDT', 'ETHUSDT'}
    stable = {'USDT', 'USDC', 'BUSD', 'FDUSD', 'TUSD', 'USDP', 'DAI', 'EUR', 'EURC', 'USD1', 'PYUSD'}
    allowed = set()
    for item in info['symbols']:
        base = item.get('baseAsset', '')
        if (item.get('quoteAsset') == 'USDT' and item.get('contractType') == 'PERPETUAL'
                and item.get('status') == 'TRADING' and item['symbol'] not in excluded
                and base not in stable and not base.endswith(('UP', 'DOWN', 'BULL', 'BEAR'))):
            allowed.add(item['symbol'])
    eligible = [t for t in tickers if t['symbol'] in allowed]
    liquid = sorted((t for t in eligible if float(t['quoteVolume']) >= 5_000_000), key=lambda x: float(x['quoteVolume']), reverse=True)[:60]
    movers = sorted((t for t in eligible if float(t['quoteVolume']) >= 3_000_000), key=lambda x: abs(float(x['priceChangePercent'])), reverse=True)
    result, seen = [], set()
    for item in liquid + movers:
        if item['symbol'] not in seen and len(result) < min(80, max(0, top)):
            result.append(item['symbol'])
            seen.add(item['symbol'])
    return result


def scan_symbol(symbol, ticker):
    rows15 = request('/fapi/v1/klines', {'symbol': symbol, 'interval': '15m', 'limit': 220})
    rows1h = request('/fapi/v1/klines', {'symbol': symbol, 'interval': '1h', 'limit': 120})
    now = int(time.time()*1000)
    candles, hourly = closed_klines(rows15, now), closed_klines(rows1h, now)
    if len(candles) < 50 or len(hourly) < 50:
        raise ValueError('insufficient closed candles')
    return detect(symbol, candles, hourly, ticker)


def main(argv=None):
    parser = argparse.ArgumentParser(description='合约观察候选检测器（不下单）')
    parser.add_argument('--min-score', type=float, default=70)
    parser.add_argument('--top', type=int, default=80)
    parser.add_argument('--symbols', help='逗号分隔的交易对')
    parser.add_argument('--pretty', action='store_true')
    args = parser.parse_args(argv)
    STOP.clear()
    output = dict(scanned_at=dt.datetime.now(dt.timezone.utc).isoformat(), universe=0, scanned=0, failed=0, errors=[], signals=[])
    try:
        tickers = request('/fapi/v1/ticker/24hr')
        ticker_map = {t['symbol']: t for t in tickers}
        symbols = list(dict.fromkeys(s.strip().upper() for s in args.symbols.split(',') if s.strip())) if args.symbols is not None else universe(request('/fapi/v1/exchangeInfo'), tickers, args.top)
        output['universe'] = len(symbols)
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(scan_symbol, symbol, ticker_map.get(symbol, {})): symbol for symbol in symbols}
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    results = future.result()
                    output['scanned'] += 1
                    if results:
                        best = max(results, key=lambda s: s['score'])
                        if best['score'] >= args.min_score:
                            output['signals'].append(best)
                except RateLimited:
                    STOP.set()
                    output['failed'] += 1
                    for pending in futures:
                        pending.cancel()
                except Exception as exc:
                    output['failed'] += 1
                    if not STOP.is_set():
                        output['errors'].append({'symbol': symbol, 'error': str(exc)})
        output['signals'].sort(key=lambda s: s['score'], reverse=True)
    except RateLimited:
        STOP.set()
    except Exception as exc:
        output['errors'].append({'error': str(exc)})
    if STOP.is_set():
        output['errors'].append({'error': 'rate_limited'})
    print(json.dumps(output, ensure_ascii=False, indent=2 if args.pretty else None, allow_nan=False))
    return 0 if not output['errors'] else 1


if __name__ == '__main__':
    sys.exit(main())

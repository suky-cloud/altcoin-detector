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
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed

BASE = 'https://fapi.binance.com'
STOP = threading.Event()
REMINDER_SCORE = 70
STRONG_SCORE = 75
FEE_RATE = 0.0005
REGIME_WITH_TREND = 4
REGIME_AGAINST_TREND = -6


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
        if exc.code in (418, 429):
            STOP.set()
            raise RateLimited() from exc
        raise


def funding_map(rows):
    """Parse the bulk premium index, ignoring malformed individual records."""
    if not isinstance(rows, list):
        raise ValueError('invalid premium index response')
    result = {}
    for row in rows:
        try:
            symbol = row['symbol']
            rate = float(row['lastFundingRate'])
            timestamp = int(row['nextFundingTime'])
            if not isinstance(symbol, str) or not symbol or not math.isfinite(rate) or timestamp <= 0:
                continue
            next_time = dt.datetime.fromtimestamp(timestamp / 1000, dt.timezone.utc).isoformat()
            result[symbol] = (rate, next_time)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
    return result


def apply_funding(signal, funding):
    rate, next_time = funding.get(signal['symbol'], (None, None))
    signal.update(funding_rate=rate, funding_rate_pct=rate * 100 if rate is not None else None,
                  next_funding_time=next_time)
    adjustment = 0
    if rate:
        paying = signal.get('side') == ('long' if rate > 0 else 'short')
        magnitude = abs(rate)
        if paying:
            adjustment = -10 if magnitude >= 0.001 else (-5 if magnitude >= 0.0005 else (-2 if magnitude >= 0.0003 else 0))
        else:
            adjustment = 3 if magnitude >= 0.001 else (2 if magnitude >= 0.0005 else 0)
        if adjustment:
            position = '付费' if paying else '收费'
            signal.setdefault('reasons', []).append(
                f'资金费率 {rate * 100:g}%/8h，信号方向{position}，分数调整 {adjustment:+d}')
    signal['funding_adj'] = adjustment
    signal.setdefault('score_breakdown', {})['funding'] = adjustment
    if 'score' in signal:
        base = signal.get('raw_score', signal['score'] - signal.get('regime_adj', 0))
        signal['score'] = max(0, min(signal.get('score_cap', 100),
                                     base + signal.get('regime_adj', 0) + adjustment))
    if rate is not None and abs(rate) >= 0.0005:
        payer = '多头付费' if rate > 0 else '空头付费'
        paying = signal.get('side') == ('long' if rate > 0 else 'short')
        level = '资金费率极高' if abs(rate) >= 0.001 else '资金费率偏高'
        position = '你在付费' if paying else '你在收费'
        warning = f'{level} {rate * 100:g}%/8h，{payer}，{position}'
        signal.setdefault('reasons', []).append(warning)
        if abs(rate) >= 0.001:
            signal['risk'] = f"{signal.get('risk', 'normal')}；高风险提示：{warning}"
    return signal


def closed_klines(rows, now_ms=None, interval_ms=None):
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    candles = []
    for row in rows:
        start, end = int(row[0]), int(row[6])
        if end >= now_ms:
            continue
        o, h, low, close, volume = map(float, row[1:6])
        if (not all(map(math.isfinite, (o, h, low, close, volume))) or volume < 0
                or not 0 < low <= min(o, close) <= max(o, close) <= h):
            raise ValueError('invalid OHLCV')
        if interval_ms and (start % interval_ms or end != start + interval_ms - 1
                            or (candles and start != candles[-1]['close_time'] + 1)):
            raise ValueError('invalid or discontinuous kline times')
        candles.append(dict(time=start, open=o, high=h, low=low, close=close,
                            volume=volume, close_time=end))
    if interval_ms and candles and candles[-1]['close_time'] != now_ms // interval_ms * interval_ms - 1:
        raise ValueError('stale klines')
    return candles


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


def market_regime(cutoff_ms, warnings=None):
    """Require both majors' price and their last two swing pairs to agree."""
    directions = []
    for symbol in ('BTCUSDT', 'ETHUSDT'):
        try:
            rows = request('/fapi/v1/klines', {'symbol': symbol, 'interval': '4h', 'limit': 120})
            candles = closed_klines(rows, cutoff_ms, 14_400_000)
            highs, lows = swings(candles, 'high'), swings(candles, 'low')
            if len(candles) < 60:
                raise ValueError('insufficient regime history')
            if len(highs) < 2 or len(lows) < 2:
                return 'neutral'
            closes = [c['close'] for c in candles]
            average = ema(closes, 50)
            if closes[-1] < average and highs[-1][1] < highs[-2][1] and lows[-1][1] < lows[-2][1]:
                directions.append('bearish')
            elif closes[-1] > average and highs[-1][1] > highs[-2][1] and lows[-1][1] > lows[-2][1]:
                directions.append('bullish')
            else:
                return 'neutral'
        except RateLimited:
            raise
        except Exception as exc:
            if warnings is not None:
                warnings.append({'source': 'regime', 'symbol': symbol, 'error': type(exc).__name__})
            return 'neutral'
    return directions[0] if directions[0] == directions[1] else 'neutral'


def apply_regime(signal, regime):
    aligned = (regime == 'bullish' and signal.get('side') == 'long'
               or regime == 'bearish' and signal.get('side') == 'short')
    adjustment = 0 if regime == 'neutral' else (REGIME_WITH_TREND if aligned else REGIME_AGAINST_TREND)
    signal['regime'], signal['regime_adj'] = regime, adjustment
    # Apply the existing cap after the adjustment, using the uncapped raw score.
    signal['score'] = max(0, min(signal.get('score_cap', 100), signal.get('raw_score', signal['score']) + adjustment))
    label = {'bearish': '偏空', 'bullish': '偏多', 'neutral': '中性'}[regime]
    explanation = '顺势加分' if adjustment > 0 else ('逆大趋势，扣分' if adjustment < 0 else '不调整分数')
    signal.setdefault('reasons', []).append(f'大趋势{label}，{explanation}')
    return signal


def horizontal_levels(points, length, a):
    """Count only swings within half an ATR of the final reported level."""
    recent = [v for i, v in points if i >= length - 96]
    seen = set()
    for seed in recent:
        group = [v for v in recent if abs(v - seed) <= 0.5*a]
        while len(group) >= 2:
            level = sum(group) / len(group)
            kept = [v for v in group if abs(v - level) <= 0.5*a]
            if len(kept) == len(group):
                candidate = (len(group), level)
                if candidate not in seen:
                    seen.add(candidate)
                    yield candidate
                break
            group = kept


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
    if long:
        return closes[-1] >= e50 or e20 >= e50
    return closes[-1] <= e50 or e20 <= e50


def scenarios(entry, stop, tp1, tp2, direction):
    """10U margin, fixed quantity and fees on both entry and exit notionals."""
    def pnl(leverage, target):
        notional = 10 * leverage
        gross = direction * (target - entry) / entry * notional
        fees = FEE_RATE * notional * (1 + target / entry)
        return gross - fees

    def amounts(leverage):
        return dict(tp1=pnl(leverage, tp1), tp2=pnl(leverage, tp2), stop=pnl(leverage, stop))

    fixed = amounts(10)
    win, loss = fixed['tp1'], -fixed['stop']
    fixed['breakeven_winrate_tp1'] = loss / (win + loss) if win > 0 else None
    leverage = next((n for n in range(10, 0, -1) if pnl(n, stop) >= -1), 1)
    rec = amounts(leverage)
    rec.update(leverage=leverage, over_budget=rec['stop'] < -1)
    return fixed, rec


def make_signal(symbol, kind, long, candles, hourly, ticker, level, touches, ratio, quality,
                risk='normal', note=None, trend_mode='required', stop_override=None, timeframe='15m'):
    c = candles[-1]
    a = atr(candles)
    price = c['close']
    change = float(ticker.get('priceChangePercent', 0))
    quote = float(ticker.get('quoteVolume', 0))
    distance = abs(price-level) / a
    aligned = trend_ok(hourly, long)
    span = max(c['high'] - c['low'], 1e-12)
    body_ratio = abs(c['close'] - c['open']) / span
    trend_period = '1h' if timeframe == '15m' else '4h'
    trend_label = '1小时' if timeframe == '15m' else '4小时'
    breakdown = {
        # Line quality and background trend dominate the ranking.
        'touches': min(20, 12 + max(0, touches-2)*2),
        'volume': min(15, round(max(0, ratio-0.5) * 7.5)),
        f'trend_{trend_period}': 20 if aligned else (10 if trend_mode == 'soft' else 0),
        'freshness_distance': max(0, round(15 - min(distance, 1.5)*7)),
        'candle_quality': round(5 + 10 * body_ratio) if quality else 5,
        'liquidity': min(10, max(0, round(4 * math.log10(max(quote, 1)/1_000_000) + 3))),
        'overheat_penalty': -15 if (change > 30 if long else change < -30) else 0,
    }
    raw_score = sum(breakdown.values())
    cap = 100
    gate = None
    if not aligned and trend_mode == 'required':
        cap = REMINDER_SCORE - 1
        gate = f'{trend_label}趋势未对齐'
    elif touches < 3 and not (ratio >= 1.8 and aligned):
        cap = STRONG_SCORE - 1
        gate = '触点计分不足3次且未同时满足量比≥1.8和趋势对齐'
    score = max(0, min(cap, raw_score))
    # Zone spans the level and the confirmed close; risk is measured from its midpoint.
    zone = sorted([level, price])
    entry = sum(zone)/2
    stop_buffer = 0.75 if timeframe == '1h' else 0.5
    stop = stop_override if stop_override is not None else (level - stop_buffer*a if long else level + stop_buffer*a)
    direction = 1 if long else -1
    if stop <= 0 or (stop >= zone[0] if long else stop <= zone[1]):
        return None
    r = direction * (entry - stop)
    tp1_default, tp1_min, tp1_max, tp2_multiple = (
        (1.8, 1.4, 2.5, 3.0) if timeframe == '1h' else (1.5, 1.2, 2.0, 2.5))
    tp1, tp2 = entry + direction*tp1_default*r, entry + direction*tp2_multiple*r
    structures = swings(candles[:-1], 'high' if long else 'low')
    eligible = [v for _, v in structures if tp1_min*r <= direction*(v-entry) <= tp1_max*r]
    if eligible:
        tp1 = min(eligible, key=lambda v: direction*(v-entry))
    if tp2 <= 0 or direction*(tp2-tp1) <= 0:
        return None
    structure = ('两个摆动高点依次降低' if kind == 'pump_exhaustion_short'
                 else f'测试或触线 {touches} 次')
    reasons = ['观察候选，需人工确认', structure, f'量比 {ratio:.2f}']
    if timeframe == '1h':
        reasons.append('长线档止盈止损已放大（假突破止损规则不变）')
    if aligned:
        reasons.append(f'{trend_label}趋势对齐')
    elif trend_mode == 'soft':
        reasons.append('震荡博弈位，不要求趋势对齐')
    if gate:
        reasons.append(f'{gate}，上限{cap}分')
    if note:
        reasons.append(note)
    fixed, rec = scenarios(entry, stop, tp1, tp2, direction)
    if rec['over_budget']:
        reasons.append('1x止损仍超过1U预算，无符合预算的整数杠杆')
    if fixed['breakeven_winrate_tp1'] is None:
        reasons.append('止盈1扣费后无正收益')
    result = dict(symbol=symbol, name=symbol[:-4] if symbol.endswith('USDT') else symbol,
                  pnl_10u_margin_10x=fixed, raw_score=raw_score, score_cap=cap,
                  recommended=rec,
                  type=kind, timeframe=timeframe, side='long' if long else 'short', score=score,
                  entry_note='位置到最近收盘价之间，不追价' if distance > 0.3 else '最近收盘价附近',
                  score_breakdown=breakdown, price=price, level=level, entry_zone=zone,
                  stop=stop, tp1=tp1, tp2=tp2, rr_tp1=abs(tp1-entry)/r, atr=a,
                  vol_ratio=ratio, change_24h_pct=change, quote_volume_24h=quote,
                  candle_time=dt.datetime.fromtimestamp(c['time']/1000, dt.timezone.utc).isoformat(),
                  reasons=reasons, invalidation='收盘跌破止损位，观察失效' if long else '收盘突破止损位，观察失效',
                  risk=risk, chart_url='https://www.binance.com/zh-CN/futures/'+symbol)
    if note:
        result['note'] = note
    return result


def range_pattern(c, prev, long, level, a):
    span, body = c['high']-c['low'], abs(c['close']-c['open'])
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
    return rejection, engulf, false_break, stop_fb


def detect(symbol, candles, hourly, ticker, timeframe='15m'):
    if timeframe not in ('15m', '1h'):
        raise ValueError('unsupported timeframe')
    if len(candles) < 50 or len(hourly) < 50:
        return []
    a = atr(candles)
    if a <= 0:
        return []
    c, prev = candles[-1], candles[-2]
    highs, lows = swings(candles, 'high'), swings(candles, 'low')
    signals = []
    def signal_for(*args, **kwargs):
        return make_signal(*args, **kwargs, timeframe=timeframe)
    resistance = list(horizontal_levels(highs, len(candles), a))
    support = list(horizontal_levels(lows, len(candles), a))
    ratio = volume_ratio(candles, -2)
    for long, levels, kind in [(True, resistance, 'breakout_long'), (False, support, 'breakdown_short')]:
        candidates = []
        direction = 1 if long else -1
        for count, level in levels:
            # Fresh crossing only: the bar before the two confirmation bars
            # must still be on the other side of the level, otherwise the
            # breakout already happened and this alert would be stale.
            valid = (direction * (candles[-3]['close'] - level) <= 0 and
                     all(direction * (bar['close'] - level) > 0 and
                         direction * (bar['close'] - bar['open']) > 0 for bar in (prev, c)))
            if valid and ratio >= 1.3 and abs(c['close']-level) <= 1.2*a:
                candidates.append((abs(c['close']-level), level, count))
        if candidates:
            _, level, count = min(candidates)
            signals.append(signal_for(symbol, kind, long, candles, hourly, ticker, level, count, ratio, True))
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
            valid = (abs(c['low']-level) <= 0.35*a and 0.1*a <= c['close']-level <= a
                     and c['close'] > c['open']
                     and (c['open']-c['low'] >= body*0.5 or c['close'] >= c['low']+span/2))
        else:
            valid = (abs(c['high']-level) <= 0.35*a and 0.1*a <= level-c['close'] <= a
                     and c['close'] < c['open']
                     and (c['high']-c['open'] >= body*0.5 or c['close'] <= c['low']+span/2))
        if touches >= 2 and valid and trend_ok(hourly, long):
            signals.append(signal_for(symbol, kind, long, candles, hourly, ticker, level, touches, volume_ratio(candles), True))
    # Contested / range positions: mixed bullish-bearish candles battling at
    # a repeatedly tested level. No strong trend required; the opportunity
    # is the level quality plus a rejection or false-break candle.
    recent12 = candles[-12:]
    ups = sum(x['close'] > x['open'] for x in recent12)
    downs = sum(x['close'] < x['open'] for x in recent12)
    alternations = sum((x['close'] - x['open']) * (y['close'] - y['open']) < 0
                       for x, y in zip(recent12, recent12[1:]))
    battle = ups >= 4 and downs >= 4 and alternations >= 5
    ratio_c = volume_ratio(candles)
    for long, levels, range_kind, false_kind in [
            (True, support, 'range_support_long', 'false_break_long'),
            (False, resistance, 'range_resistance_short', 'false_break_short')]:
        # Prefer the most tested level that actually matches the current pattern.
        for count, level in sorted(levels, key=lambda item: -item[0]):
            if count < 3:
                break
            rejection, engulf, false_break, stop_fb = range_pattern(c, prev, long, level, a)
            if false_break and ratio_c >= 1.0:
                signal = signal_for(
                    symbol, false_kind, long, candles, hourly, ticker, level, count,
                    ratio_c, True, note='假突破收回，多空博弈位，止损放影线外',
                    trend_mode='soft', stop_override=stop_fb)
            elif battle and (rejection or engulf) and ratio_c >= 0.3:
                note = '震荡博弈位：阴阳交替、位被反复测试' + ('，吞没确认' if engulf else '，拒绝形态确认')
                signal = signal_for(
                    symbol, range_kind, long, candles, hourly, ticker, level, count,
                    ratio_c, True, note=note, trend_mode='soft')
            else:
                continue
            if signal:
                signals.append(signal)
                break
    # Compare closes exactly four hours apart in either primary timeframe.
    bars_4h = 16 if timeframe == '15m' else 4
    change4h = (c['close']/candles[-1-bars_4h]['close']-1)*100
    pumped = change4h >= 25 or float(ticker.get('priceChangePercent', 0)) >= 50
    # First close below EMA20 only; already-below is a stale exhaustion state.
    if (pumped and ratio_c >= 1.2 and len(highs) >= 2 and highs[-1][1] < highs[-2][1]
            and prev['close'] >= ema([x['close'] for x in candles[:-1]], 20)
            and c['close'] < ema([x['close'] for x in candles], 20)):
        signals.append(signal_for(symbol, 'pump_exhaustion_short', False, candles, hourly,
                                   ticker, highs[-1][1], 2, ratio_c, True, risk='high',
                                   note='不在上升区间接空，只观察等确认'))
    return [s for s in signals if s is not None]


MAJORS = ('BTCUSDT', 'ETHUSDT', 'BNBUSDT', 'SOLUSDT', 'XRPUSDT', 'DOGEUSDT',
          'ADAUSDT', 'TRXUSDT', 'LINKUSDT', 'AVAXUSDT', 'LTCUSDT', 'BCHUSDT',
          'NEARUSDT', 'SUIUSDT', '1000PEPEUSDT')


def universe(info, tickers, top=150):
    stable = {'USDT', 'USDC', 'BUSD', 'FDUSD', 'TUSD', 'USDP', 'DAI', 'EUR', 'EURC', 'USD1', 'PYUSD'}
    allowed = set()
    for item in info['symbols']:
        base = item.get('baseAsset', '')
        if (item.get('quoteAsset') == 'USDT' and item.get('contractType') == 'PERPETUAL'
                and item.get('status') == 'TRADING'
                and base not in stable and not base.endswith(('UP', 'DOWN', 'BULL', 'BEAR'))):
            allowed.add(item['symbol'])
    eligible = [t for t in tickers if t['symbol'] in allowed]
    by_symbol = {t['symbol']: t for t in eligible}
    majors = [by_symbol[s] for s in MAJORS if s in by_symbol]
    liquid = sorted((t for t in eligible if float(t['quoteVolume']) >= 5_000_000),
                    key=lambda x: float(x['quoteVolume']), reverse=True)[:max(60, top * 2 // 3)]
    movers = sorted((t for t in eligible if float(t['quoteVolume']) >= 3_000_000),
                    key=lambda x: abs(float(x['priceChangePercent'])), reverse=True)
    result, seen = [], set()
    for item in majors + liquid + movers:
        if item['symbol'] not in seen and len(result) < min(200, max(0, top)):
            result.append(item['symbol'])
            seen.add(item['symbol'])
    return result


def valid_ticker(ticker):
    try:
        quote = float(ticker['quoteVolume'])
        change = float(ticker['priceChangePercent'])
        return math.isfinite(quote) and quote >= 0 and math.isfinite(change)
    except (KeyError, ValueError, TypeError, OverflowError):
        return False


def scan_symbol(symbol, ticker, cutoff_ms=None):
    if not valid_ticker(ticker):
        raise ValueError('missing or invalid 24h ticker')
    if cutoff_ms is None:
        cutoff_ms = int(time.time()*1000)
    rows15 = request('/fapi/v1/klines', {'symbol': symbol, 'interval': '15m', 'limit': 220})
    rows1h = request('/fapi/v1/klines', {'symbol': symbol, 'interval': '1h', 'limit': 120})
    rows4h = request('/fapi/v1/klines', {'symbol': symbol, 'interval': '4h', 'limit': 120})
    candles = closed_klines(rows15, cutoff_ms, 900_000)
    hourly = closed_klines(rows1h, cutoff_ms, 3_600_000)
    four_hourly = closed_klines(rows4h, cutoff_ms, 14_400_000)
    if len(candles) < 50 or len(hourly) < 50 or len(four_hourly) < 60:
        raise ValueError('insufficient closed candles')
    return (detect(symbol, candles, hourly, ticker)
            + detect(symbol, hourly, four_hourly, ticker, timeframe='1h'))


def main(argv=None):
    parser = argparse.ArgumentParser(description='合约观察候选检测器（不下单）')
    parser.add_argument('--min-score', type=float, default=REMINDER_SCORE)
    parser.add_argument('--top', type=int, default=150)
    parser.add_argument('--symbols', help='逗号分隔的交易对')
    parser.add_argument('--pretty', action='store_true')
    args = parser.parse_args(argv)
    if not 0 <= args.min_score <= 100:
        parser.error('--min-score 必须在 0–100 之间')
    STOP.clear()
    cutoff_ms = int(time.time()*1000)
    scanned_at = dt.datetime.fromtimestamp(cutoff_ms/1000, dt.timezone.utc)
    output = dict(scanned_at=scanned_at.isoformat(), universe=0, scanned=0, failed=0,
                  errors=[], warnings=[], signals=[], regime='neutral')
    try:
        tickers = request('/fapi/v1/ticker/24hr')
        ticker_map = {}
        for ticker in tickers:
            if not isinstance(ticker, dict) or not isinstance(ticker.get('symbol'), str):
                output['errors'].append({'error': 'invalid ticker record'})
            elif valid_ticker(ticker):
                ticker_map[ticker['symbol']] = ticker
            elif args.symbols is None:
                output['errors'].append({'symbol': ticker['symbol'], 'error': 'invalid 24h ticker'})
        if args.symbols is not None:
            symbols = list(dict.fromkeys(s.strip().upper() for s in args.symbols.split(',') if s.strip()))
        else:
            if not ticker_map:
                raise ValueError('no valid 24h tickers')
            symbols = universe(request('/fapi/v1/exchangeInfo'), ticker_map.values(), args.top)
        output['universe'] = len(symbols)
        if not symbols:
            raise ValueError('empty scan universe')
        try:
            funding = funding_map(request('/fapi/v1/premiumIndex'))
            missing = len(set(symbols) - funding.keys())
            if missing:
                output['warnings'].append({'source': 'funding', 'missing': missing})
        except RateLimited:
            raise
        except Exception as exc:
            output['warnings'].append({'source': 'funding', 'error': type(exc).__name__})
            funding = {}
        output['regime'] = market_regime(cutoff_ms, output['warnings'])
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(scan_symbol, symbol, ticker_map.get(symbol), cutoff_ms): symbol
                       for symbol in symbols}
            cancelling = False
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    results = future.result()
                    selected = []
                    if results:
                        for signal in results:
                            apply_regime(signal, output['regime'])
                            apply_funding(signal, funding)
                        for timeframe in ('15m', '1h'):
                            candidates = [s for s in results if s.get('timeframe', '15m') == timeframe]
                            if candidates:
                                best = max(candidates, key=lambda s: s['score'])
                                if best['score'] >= args.min_score:
                                    selected.append(best)
                    output['signals'].extend(selected)
                    output['scanned'] += 1
                except RateLimited:
                    STOP.set()
                    output['failed'] += 1
                    if not cancelling:
                        cancelling = True
                        for pending in futures:
                            pending.cancel()
                except CancelledError:
                    output['failed'] += 1
                except Exception as exc:
                    output['failed'] += 1
                    output['errors'].append({'symbol': symbol, 'error': str(exc)})
        output['signals'].sort(key=lambda s: (-s['score'], s['symbol']))
    except RateLimited:
        STOP.set()
        output['failed'] = output['universe'] - output['scanned']
    except Exception as exc:
        output['errors'].append({'error': str(exc)})
    if STOP.is_set():
        output['errors'].append({'error': 'rate_limited'})
    print(json.dumps(output, ensure_ascii=False, indent=2 if args.pretty else None, allow_nan=False))
    return int(bool(output['errors'] or output['failed'] or not output['scanned']))


if __name__ == '__main__':
    sys.exit(main())

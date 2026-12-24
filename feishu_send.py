#!/usr/bin/env python3
"""Send alt-detector signals to a Feishu group via a custom-bot webhook.

Reads {"new": [signals]} or raw detector output with --state. The webhook URL comes from the
FEISHU_WEBHOOK_URL environment variable, or from an env file named by
ALT_DETECTOR_ENV_FILE (default: ./.env). --dry-run prints instead of sending.
"""
import argparse
import datetime as dt
import http.client
import json
import os
import sys
import urllib.error
import urllib.request

import hook_filter
from detector import REMINDER_SCORE, STRONG_SCORE

TYPE_CN = {
    'breakout_long': '放量突破压力位', 'breakdown_short': '放量跌破支撑',
    'support_bounce_long': '上升趋势线支撑回踩',
    'resistance_reject_short': '下降趋势线阻力拒绝',
    'range_support_long': '震荡支撑博弈做多',
    'range_resistance_short': '震荡阻力博弈做空',
    'false_break_long': '假跌破收回做多', 'false_break_short': '假突破收回做空',
    'pump_exhaustion_short': '爆拉力竭做空观察（高风险）',
}


def fmt_price(x):
    return f"{x:.6g}"


def format_signal(s):
    if s['side'] not in ('long', 'short'):
        raise ValueError('invalid side')
    grade = '强信号' if s['score'] >= STRONG_SCORE else '观察级'
    side = '做多观察' if s['side'] == 'long' else '做空观察'
    timeframe = s.get('timeframe', '15m')
    period = {'15m': '短线 15m', '1h': '长趋势 1h'}.get(timeframe, timeframe)
    rec = s.get('recommended') or {}
    pnl = s.get('pnl_10u_margin_10x') or {}
    lines = [
        f"【{grade} {s['score']}分｜{period}】{s.get('name') or s['symbol']} {side}｜{TYPE_CN.get(s['type'], s['type'])}",
        f"大趋势：{ {'bearish': '偏空', 'bullish': '偏多', 'neutral': '中性'}.get(s.get('regime'), '中性') }",
        f"入场区 {fmt_price(s['entry_zone'][0])}–{fmt_price(s['entry_zone'][1])}"
        f"（{s.get('entry_note', '')}）",
        f"止损 {fmt_price(s['stop'])}｜止盈1 {fmt_price(s['tp1'])}｜止盈2 {fmt_price(s['tp2'])}",
    ]
    funding = s.get('funding_rate_pct')
    if funding is None:
        lines.append('资金费率：无数据')
    else:
        payer = '多头付费' if funding > 0 else ('空头付费' if funding < 0 else '无付费')
        try:
            next_time = dt.datetime.fromisoformat(s['next_funding_time'].replace('Z', '+00:00'))
            if next_time.tzinfo is None:
                raise ValueError('missing timezone')
            settlement = next_time.astimezone(dt.timezone(dt.timedelta(hours=8))).strftime('%H:%M')
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            settlement = '无数据'
        lines.append(f'资金费率 {funding:g}%/8h（{payer}），下次结算时间（北京时间 {settlement}）')
    if rec:
        label = '超预算，仅对照' if rec.get('over_budget') else '推荐杠杆'
        lines.append(
            f"{label} {rec['leverage']}x（10U本金）：止盈1 {rec['tp1']:+.2f}U / "
            f"止盈2 {rec['tp2']:+.2f}U / 止损 {rec['stop']:+.2f}U")
    if pnl:
        rate = pnl.get('breakeven_winrate_tp1')
        rate_text = f"{rate*100:.1f}%" if rate is not None and 0 <= rate <= 1 else '不适用'
        lines.append(
            f"10x对照：止盈1 {pnl['tp1']:+.2f}U / 止盈2 {pnl['tp2']:+.2f}U / "
            f"止损 {pnl['stop']:+.2f}U，TP1保本胜率 {rate_text}")
    lines.append('，'.join(s.get('reasons') or []))
    lines.append(f"失效：{s.get('invalidation', '')}")
    lines.append(s.get('chart_url', ''))
    return '\n'.join(lines)


def message_text(data):
    signals = [s for s in hook_filter.checked_signals(data, 'new')
               if s['score'] >= hook_filter.ALERT_SCORE
               and (s.get('quote_volume_24h') or 0) >= hook_filter.ALERT_MIN_QUOTE_VOLUME_24H]
    if hook_filter.incomplete(data):
        print('扫描不完整', file=sys.stderr)
    if data.get('warnings'):
        print('扫描降级', file=sys.stderr)
    if not signals:
        return ''
    json.dumps(signals, allow_nan=False)
    return '山寨币观察候选（不下单，评分不代表胜率）\n情景按区间中值入场，含估算手续费，未计滑点和资金费。\n\n' + '\n\n'.join(
        format_signal(s) for s in signals)


def deliver(data, dry):
    text = message_text(data)
    if not text:
        print('no signals')
        return 0
    if dry:
        print(text)
        return 0
    webhook = os.environ.get('FEISHU_WEBHOOK_URL', '')
    if not webhook:
        env_file = os.environ.get('ALT_DETECTOR_ENV_FILE', '.env')
        try:
            with open(env_file, encoding='utf-8') as fh:
                for line in fh:
                    if line.startswith('FEISHU_WEBHOOK_URL='):
                        webhook = line.strip().split('=', 1)[1].strip().strip('"').strip("'")
        except OSError as exc:
            print(f'webhook config unavailable ({type(exc).__name__})', file=sys.stderr)
            return 1
    if not webhook.startswith('https://open.feishu.cn/'):
        print('webhook missing/invalid', file=sys.stderr)
        return 1
    body = json.dumps({'msg_type': 'text', 'content': {'text': text}},
                      ensure_ascii=False).encode()
    req = urllib.request.Request(webhook, data=body,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.load(resp)
    except urllib.error.HTTPError as exc:
        print(f'webhook HTTP {exc.code}', file=sys.stderr)
        return 1
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print(f'webhook request failed ({type(exc).__name__})', file=sys.stderr)
        return 1
    code = result.get('code') if isinstance(result, dict) else None
    if type(code) is not int or code != 0:
        print(f'webhook rejected code={code if type(code) is int else "invalid"}', file=sys.stderr)
        return 1
    print('sent')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--state', help='直接读取检测结果，发送成功后更新去重文件')
    args = parser.parse_args(argv)
    try:
        data = json.load(sys.stdin)
        if args.state:
            return hook_filter.process(data, args.state, args.dry_run,
                                       lambda payload: deliver(payload, args.dry_run))
        return deliver(data, args.dry_run) or int(hook_filter.incomplete(data))
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError,
            ImportError) as exc:
        print(f'reminder failed ({type(exc).__name__})', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())

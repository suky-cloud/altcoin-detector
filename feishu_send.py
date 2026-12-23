#!/usr/bin/env python3
"""Send alt-detector signals to a Feishu group via a custom-bot webhook.

Reads {"new": [signals]} JSON on stdin. The webhook URL comes from the
FEISHU_WEBHOOK_URL environment variable, or from an env file named by
ALT_DETECTOR_ENV_FILE (default: ./.env). --dry-run prints instead of sending.
"""
import json
import os
import sys
import urllib.request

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
    grade = '强信号' if s['score'] >= 75 else '观察级'
    side = '做多观察' if s['side'] == 'long' else '做空观察'
    rec = s.get('recommended') or {}
    pnl = s.get('pnl_10u_margin_10x') or {}
    lines = [
        f"【{grade} {s['score']}分】{s['name']} {side}｜{TYPE_CN.get(s['type'], s['type'])}",
        f"入场区 {fmt_price(s['entry_zone'][0])}–{fmt_price(s['entry_zone'][1])}"
        f"（{s.get('entry_note', '')}）",
        f"止损 {fmt_price(s['stop'])}｜止盈1 {fmt_price(s['tp1'])}｜止盈2 {fmt_price(s['tp2'])}",
    ]
    if rec:
        lines.append(
            f"推荐杠杆 {rec['leverage']}x（10U本金）：止盈1 {rec['tp1']:+.2f}U / "
            f"止盈2 {rec['tp2']:+.2f}U / 止损 {rec['stop']:+.2f}U")
    if pnl:
        lines.append(
            f"10x对照：止盈1 {pnl['tp1']:+.2f}U / 止损 {pnl['stop']:+.2f}U，"
            f"保本胜率 {pnl['breakeven_winrate_tp1']*100:.1f}%")
    lines.append('；'.join(s.get('reasons', [])))
    lines.append(f"失效：{s.get('invalidation', '')}")
    lines.append(s.get('chart_url', ''))
    return '\n'.join(lines)


def main():
    dry = '--dry-run' in sys.argv
    data = json.load(sys.stdin)
    signals = data.get('new', [])
    if not signals:
        print('no signals')
        return 0
    text = '山寨币检测提醒（只提醒不下单，看盘决定）\n\n' + '\n\n'.join(
        format_signal(s) for s in signals)
    if dry:
        print(text)
        return 0
    webhook = os.environ.get('FEISHU_WEBHOOK_URL', '')
    if not webhook:
        env_file = os.environ.get('ALT_DETECTOR_ENV_FILE', '.env')
        try:
            with open(env_file) as fh:
                for line in fh:
                    if line.startswith('FEISHU_WEBHOOK_URL='):
                        webhook = line.strip().split('=', 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
    if not webhook.startswith('https://open.feishu.cn/'):
        print('webhook missing/invalid', file=sys.stderr)
        return 1
    body = json.dumps({'msg_type': 'text', 'content': {'text': text}},
                      ensure_ascii=False).encode()
    req = urllib.request.Request(webhook, data=body,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=15) as resp:
        result = json.load(resp)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get('code') == 0 else 1


if __name__ == '__main__':
    sys.exit(main())

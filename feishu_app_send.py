#!/usr/bin/env python3
"""Send alt-detector signals via the Feishu app bot (BTC图报) to a group chat.

Reads {"new": [signals]} on stdin, same format as feishu_send.py.
Credentials come from the env file named by ALT_DETECTOR_ENV_FILE
(FEISHU_APP_ID / FEISHU_APP_SECRET). Target chat: ALT_DETECTOR_CHAT_ID
environment variable, else FEISHU_BOT_GROUP_CHAT_ID from the env file.
--list-chats prints groups the bot belongs to (name, external flag, chat_id).
--dry-run prints instead of sending. Secrets are never printed.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

from detector import REMINDER_SCORE
from feishu_send import format_signal

API = 'https://open.feishu.cn/open-apis'


def load_env():
    env = {}
    path = os.environ.get('ALT_DETECTOR_ENV_FILE', '.env')
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if '=' in line and not line.startswith('#'):
                    k, v = line.split('=', 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def call(method, url, token=None, body=None):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            return json.load(exc)
        except ValueError:
            return {'code': -1, 'msg': f'HTTP {exc.code}'}


def tenant_token(env):
    result = call('POST', API + '/auth/v3/tenant_access_token/internal', body={
        'app_id': env.get('FEISHU_APP_ID', ''),
        'app_secret': env.get('FEISHU_APP_SECRET', ''),
    })
    if result.get('code') != 0:
        raise RuntimeError(f"token failed code={result.get('code')} {result.get('msg')}")
    return result['tenant_access_token']


def list_chats(token):
    result = call('GET', API + '/im/v1/chats?page_size=50', token)
    if result.get('code') != 0:
        print(f"list chats failed code={result.get('code')} {result.get('msg')}", file=sys.stderr)
        return 1
    for chat in (result.get('data') or {}).get('items', []):
        print(chat.get('name'), '| external:', chat.get('external'),
              '| chat_id:', chat.get('chat_id'))
    return 0


def deliver(data, env, dry):
    signals = [s for s in data.get('new', []) if REMINDER_SCORE <= s['score'] <= 100]
    if not signals:
        print('no signals')
        return 0
    text = ('山寨币观察候选（不下单，评分不代表胜率）\n'
            '情景按区间中值入场，含估算手续费，未计滑点和资金费。\n\n'
            + '\n\n'.join(format_signal(s) for s in signals))
    if dry:
        print(text)
        return 0
    chat_id = os.environ.get('ALT_DETECTOR_CHAT_ID') or env.get('FEISHU_BOT_GROUP_CHAT_ID', '')
    if not chat_id:
        print('chat id missing', file=sys.stderr)
        return 1
    token = tenant_token(env)
    result = call('POST', API + '/im/v1/messages?receive_id_type=chat_id', token, {
        'receive_id': chat_id,
        'msg_type': 'text',
        'content': json.dumps({'text': text}, ensure_ascii=False),
    })
    if result.get('code') != 0:
        print(f"send failed code={result.get('code')} {result.get('msg')}", file=sys.stderr)
        return 1
    print('sent')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--list-chats', action='store_true')
    args = parser.parse_args(argv)
    env = load_env()
    try:
        if args.list_chats:
            return list_chats(tenant_token(env))
        return deliver(json.load(sys.stdin), env, args.dry_run)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print(f'app send failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())

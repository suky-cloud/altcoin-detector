#!/usr/bin/env python3
"""Feishu app bot. Read filtered JSON or raw detector JSON with --state.

--send-text consumes already formatted stdin and needs only the standard library.
The cron runner streams this file to the host holding the app credentials.
"""
import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.request

API = 'https://open.feishu.cn/open-apis'


class DeliveryError(Exception):
    """Only fixed labels and numeric status codes may be included."""


def load_env():
    env = {}
    path = os.environ.get('ALT_DETECTOR_ENV_FILE', '.env')
    try:
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if '=' in line and not line.startswith('#'):
                    k, v = line.split('=', 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError as exc:
        raise DeliveryError(f'config {type(exc).__name__}') from exc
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
        raise DeliveryError(f'HTTP {exc.code}') from exc


def check(result, stage):
    code = result.get('code') if isinstance(result, dict) else None
    if type(code) is not int or code != 0:
        raise DeliveryError(f'{stage} code={code if type(code) is int else "invalid"}')


def tenant_token(env):
    if not env.get('FEISHU_APP_ID') or not env.get('FEISHU_APP_SECRET'):
        raise DeliveryError('credentials missing')
    result = call('POST', API + '/auth/v3/tenant_access_token/internal', body={
        'app_id': env['FEISHU_APP_ID'],
        'app_secret': env['FEISHU_APP_SECRET'],
    })
    check(result, 'token')
    token = result.get('tenant_access_token')
    if not isinstance(token, str) or not token.strip():
        raise DeliveryError('token missing')
    return token


def list_chats(token):
    result = call('GET', API + '/im/v1/chats?page_size=50', token)
    check(result, 'list')
    for chat in result['data']['items']:
        print(chat.get('name'), '| external:', chat.get('external'),
              '| chat_id:', chat.get('chat_id'))
    return 0


def send_text(text, env, dry):
    if not text.strip():
        raise DeliveryError('empty message')
    if dry:
        print(text)
        return 0
    if env is None:
        env = load_env()
    chat_id = os.environ.get('ALT_DETECTOR_CHAT_ID') or env.get('FEISHU_BOT_GROUP_CHAT_ID', '')
    if not chat_id.strip():
        raise DeliveryError('chat id missing')
    token = tenant_token(env)
    result = call('POST', API + '/im/v1/messages?receive_id_type=chat_id', token, {
        'receive_id': chat_id,
        'msg_type': 'text',
        'content': json.dumps({'text': text}, ensure_ascii=False),
    })
    check(result, 'send')
    message_id = (result.get('data') or {}).get('message_id')
    if not isinstance(message_id, str) or not message_id.strip():
        raise DeliveryError('message id missing')
    print('sent', flush=True)
    return 0


def deliver(data, env, dry):
    from feishu_send import message_text
    text = message_text(data)
    if not text:
        print('no signals')
        return 0
    return send_text(text, env, dry)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--list-chats', action='store_true')
    mode.add_argument('--send-text', action='store_true')
    mode.add_argument('--state', help='raw scan input, commit cooldown after acknowledgement')
    args = parser.parse_args(argv)
    try:
        if args.list_chats:
            if args.dry_run:
                raise DeliveryError('list disabled in dry run')
            return list_chats(tenant_token(load_env()))
        if args.send_text:
            return send_text(sys.stdin.read(), None, args.dry_run)
        import hook_filter
        data = json.load(sys.stdin)
        if args.state:
            return hook_filter.process(data, args.state, args.dry_run,
                                       lambda payload: deliver(payload, None, args.dry_run))
        return deliver(data, None, args.dry_run) or int(hook_filter.incomplete(data))
    except DeliveryError as exc:
        print(f'app send failed: {exc}', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, ImportError,
            OverflowError, RuntimeError, http.client.HTTPException) as exc:
        print(f'app send failed: {type(exc).__name__}', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())

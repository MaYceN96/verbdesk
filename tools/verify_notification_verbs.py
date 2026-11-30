"""Real notification acceptance using disposable owned AUMIDs and WinRT history.

Only known fixture titles/identities are mutated. Foreign notification content
is never logged; salted fingerprints are compared only within this run.
"""
from __future__ import annotations
import argparse
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
import hashlib
import json
import socket
from pathlib import Path
import subprocess
import sys
import time
import traceback
import uuid
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dv.app import App
from dv.providers.ad import AgentDesktopProvider

U = C.WinDLL('user32', use_last_error=True)
U.GetForegroundWindow.restype = W.HWND
U.IsWindow.argtypes = [W.HWND]
U.SetForegroundWindow.argtypes = [W.HWND]
U.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
U.GetCursorPos.argtypes = [C.POINTER(W.POINT)]
U.SetCursorPos.argtypes = [C.c_int, C.c_int]


def key(code, up=False):
    U.keybd_event(code, 0, 2 if up else 0, 0)


def foreground_class():
    buf = C.create_unicode_buffer(256)
    U.GetClassNameW(U.GetForegroundWindow(), buf, len(buf))
    return buf.value


def ensure_center():
    if foreground_class() != 'Windows.UI.Core.CoreWindow':
        key(0x5B)
        try:
            key(0x4E); key(0x4E, True)
        finally:
            key(0x5B, True)
        time.sleep(.7)


def fixture(mode, identity, tag='dvtest', title=None):
    argv = ['powershell.exe', '-NoProfile', '-NonInteractive', '-File',
            str(ROOT / 'tools/notification_fixture.ps1'), '-Mode', mode,
            '-AppId', identity['appid'], '-Name', identity['name'], '-Tag', tag]
    if title is not None:
        argv += ['-Title', title]
    p = subprocess.run(argv, capture_output=True, text=True, encoding='utf-8',
                       errors='replace', timeout=20,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if p.returncode:
        raise RuntimeError('owned fixture failed: ' + p.stderr[-1800:])
    return json.loads(p.stdout)


def data(receipt):
    return receipt.get('observed', {}).get('data', {})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--headed', action='store_true', help='Explicit repo-only foreground permission')
    parser.add_argument('--foreground', action='store_true', help='Use public per-call notification foreground permission')
    parser.add_argument('--entry', choices=['repo', 'http', 'mcp'], default='repo')
    opts = parser.parse_args()
    if opts.entry != 'repo' and (opts.headed or not opts.foreground):
        parser.error('Installed entries require --foreground and do not allow --headed')
    run = uuid.uuid4().hex[:10]
    out = ROOT / 'reports' / ('notification-verbs-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + run)
    out.mkdir(parents=True)
    target = {'appid': 'DV.Acceptance.' + uuid.uuid4().hex[:12], 'name': 'DV Test Target ' + run}
    control = {'appid': 'DV.Acceptance.' + uuid.uuid4().hex[:12], 'name': 'DV Test Control ' + run}
    report = {'schema': 'desktop-verbs.notification-acceptance.v1', 'completed': False,
              'scope': opts.entry + ' + pinned AD; WinRT history independent effect oracle',
              'headed': opts.headed, 'fixtures': {'target': target, 'control': control},
              'per_call_foreground': opts.foreground,
              'cases': [], 'cleanup': {}}
    original = U.GetForegroundWindow()
    cursor = W.POINT(); U.GetCursorPos(C.byref(cursor))
    salt = uuid.uuid4().hex
    app = None
    connection = stream = relay = opener = None
    api_key = None
    statuses = []

    def save():
        (out / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    def case(name, fn):
        started = time.monotonic()
        try:
            assertions, evidence = fn()
            row = {'name': name, 'assertions': assertions, 'evidence': evidence,
                   'passed': bool(assertions) and all(assertions.values())}
        except Exception:
            row = {'name': name, 'passed': False, 'error': traceback.format_exc(limit=5)}
        row['elapsed_s'] = round(time.monotonic() - started, 3)
        report['cases'].append(row); save()
        print(json.dumps({'case': name, 'passed': row['passed']}, ensure_ascii=False), flush=True)
        return row['passed']

    def call(verb, **args):
        if opts.foreground:
            args.setdefault('foreground', True)
        args.setdefault('provider', 'ad')
        if opts.entry == 'http':
            assert opener is not None and isinstance(api_key, str)
            req = urllib.request.Request('http://127.0.0.1:56202/call',
                    data=json.dumps({'verb': verb, 'args': args}).encode(),
                    headers={'X-API-Key': api_key, 'Content-Type': 'application/json'})
            with opener.open(req, timeout=35) as response:
                statuses.append(response.status)
                return json.load(response)
        if opts.entry == 'mcp':
            assert relay is not None
            return relay.call(verb, args)[1]
        assert app is not None
        return app.call(verb, **args)

    def listing(**filters):
        ensure_center()
        r = call('list_notifications', **filters)
        if not r.get('ok'):
            raise RuntimeError('list_notifications failed: ' + str(r.get('error', {}).get('code')))
        d = data(r)
        items = d.get('notifications', [])
        if not isinstance(items, list):
            raise RuntimeError('unexpected notification list shape')
        return items

    def target_rows(items):
        return [n for n in items if n.get('app_name') == target['name']]

    def fingerprint(items):
        foreign = [{k: v for k, v in n.items() if k != 'index'} for n in items
                   if n.get('app_name') not in (target['name'], control['name'])]
        encoded = [json.dumps(n, sort_keys=True, ensure_ascii=False) for n in foreign]
        return sorted(hashlib.sha256((salt + s).encode()).hexdigest() for s in encoded)

    def find_title(title):
        all_items = listing()
        matches = [n for n in all_items if n.get('app_name') == target['name'] and n.get('title') == title]
        if len(matches) != 1 or not isinstance(matches[0].get('index'), int):
            raise RuntimeError('owned fixture not uniquely actionable: ' + str(len(matches)))
        return matches[0], all_items

    def create(tag):
        title = 'DV-' + run + '-' + tag
        fixture('Show', target, tag, title)
        return title

    def mutation(name, verb, tag, **extra):
        title = create(tag)
        row, before = find_title(title)
        expanded = False
        if verb == 'notification_action':
            expanded = fixture('Expand', target, tag, title)['expanded']
            row, before = find_title(title)
            if extra['action'] not in row.get('actions', []):
                raise RuntimeError('owned fixture action is not exposed after expansion')
        history_before = fixture('History', target)
        r = call(verb, index=row['index'], expected_title=title, expected_app=target['name'], **extra)
        time.sleep(.5)
        history_after = fixture('History', target)
        after = listing()
        remaining_tags = [i['tag'] for i in history_after['history']]
        checks = {'receipt_ok': r.get('ok') is True,
                  'owned_existed_in_history': tag in [i['tag'] for i in history_before['history']],
                  'owned_removed_from_history': tag not in remaining_tags,
                  'owned_absent_from_list': not any(n.get('title') == title for n in target_rows(after)),
                  'control_preserved': fixture('History', control)['count'] == 1,
                  'foreign_unchanged': fingerprint(before) == fingerprint(after)}
        return checks, {'receipt': r, 'history_before': history_before['count'],
                        'history_after': history_after['count'], 'foreign_count': len(fingerprint(after)),
                        'fixture_expanded_before_action': expanded}

    save()
    try:
        if opts.entry == 'repo':
            app = App.from_config(ROOT / 'config.json')
            app.retry.max_attempts = 1
        else:
            from dv.client import load_config
            api_key = load_config()['api_key']
            if opts.entry == 'http':
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            else:
                from verify_production_nested_scroll import Relay
                connection = socket.create_connection(('127.0.0.1', 56201), timeout=35)
                stream = connection.makefile('rwb', buffering=0)
                stream.write(f'DV-RELAY 1 key={api_key}\n'.encode())
                relay = Relay(stream)
                relay.rpc('initialize', dict(protocolVersion='2024-11-05', capabilities={},
                          clientInfo=dict(name='notification-acceptance', version='1')))
        if opts.headed:
            assert app is not None
            provider = app.providers['ad']
            assert isinstance(provider, AgentDesktopProvider)
            provider.headed = True
        def health():
            checks = {}
            for provider in ('ad', 'cua'):
                r = call('provider.health', provider=provider)
                checks[provider] = r.get('ok') is True
            return checks, {'providers': list(checks)}
        if not case('provider_health', health):
            raise RuntimeError('required provider health failed')
        fixture('Show', control, 'control', 'DV-' + run + '-control')
        def stable():
            title = create('stable')
            samples = [listing() for _ in range(3)]
            matches = [sum(n.get('title') == title for n in target_rows(s)) for s in samples]
            return {'three_stable_reads': matches == [1, 1, 1],
                    'native_history_exists': fixture('History', target)['count'] == 1}, {'owned_matches': matches}
        if not case('owned_fixture_stability', stable):
            raise RuntimeError('owned notification fixture unavailable')
        def headless_refusal():
            title = 'DV-' + run + '-stable'
            row, before = find_title(title)
            r = call('dismiss_notification', index=row['index'], expected_title=title, foreground=False)
            after = listing()
            return {'policy_denied': r.get('error', {}).get('code') == 'denied',
                    'owned_preserved': fixture('History', target)['count'] == 1,
                    'control_preserved': fixture('History', control)['count'] == 1,
                    'foreign_unchanged': fingerprint(before) == fingerprint(after)}, {'receipt': r}
        if opts.foreground and not case('default_headless_refused', headless_refusal):
            raise RuntimeError('default notification policy changed')
        def guard():
            title = 'DV-' + run + '-stable'
            row, before = find_title(title)
            r = call('dismiss_notification', index=row['index'], expected_title='DV-wrong-' + run)
            after = listing()
            return {'refused': r.get('ok') is False,
                    'identity_mismatch_reported': 'NOTIFICATION_NOT_FOUND' in r.get('error', {}).get('message', ''),
                    'owned_unchanged': fixture('History', target)['count'] == 1,
                    'control_preserved': fixture('History', control)['count'] == 1,
                    'foreign_unchanged': fingerprint(before) == fingerprint(after)}, {'receipt': r}
        if not case('wrong_identity_refused', guard):
            raise RuntimeError('identity safety guard failed')
        case('dismiss_notification', lambda: mutation('dismiss', 'dismiss_notification', 'single'))
        def all_scoped():
            create('allone'); create('alltwo')
            before = listing()
            hbefore = fixture('History', target)
            r = call('dismiss_all_notifications', app=target['name'])
            time.sleep(.5)
            after = listing(); hafter = fixture('History', target)
            return {'receipt_ok': r.get('ok') is True,
                    'multiple_owned_before': hbefore['count'] >= 2,
                    'all_owned_gone': hafter['count'] == 0,
                    'list_empty_for_target': len(target_rows(after)) == 0,
                    'control_preserved': fixture('History', control)['count'] == 1,
                    'foreign_unchanged': fingerprint(before) == fingerprint(after)}, {'receipt': r, 'before': hbefore['count'], 'after': hafter['count']}
        case('dismiss_all_notifications_scoped', all_scoped)
        case('notification_action', lambda: mutation('action', 'notification_action', 'action', action='DV Confirm'))
    except Exception:
        report['error'] = traceback.format_exc(limit=5)
    finally:
        if stream is not None:
            stream.close()
        if connection is not None:
            connection.close()
        report['http_status_counts'] = {str(status): statuses.count(status) for status in set(statuses)}
        for label, identity in [('target', target), ('control', control)]:
            try:
                r = fixture('Cleanup', identity)
                report['cleanup'][label] = r['registration_removed'] and r['history_count'] == 0
            except Exception:
                report['cleanup'][label] = False
        if foreground_class() == 'Windows.UI.Core.CoreWindow':
            key(0x1B); key(0x1B, True); time.sleep(.3)
        if original and U.IsWindow(original):
            U.SetForegroundWindow(original); time.sleep(.15)
        report['cleanup']['original_focus'] = U.GetForegroundWindow() == original
        U.SetCursorPos(cursor.x, cursor.y)
        report['completed'] = True
        report['passed'] = sum(row['passed'] for row in report['cases'])
        report['total'] = len(report['cases'])
        report['ok'] = ('error' not in report and report['total'] == (7 if opts.foreground else 6)
                        and report['passed'] == report['total'] and all(report['cleanup'].values()))
        save()
        print(json.dumps({'report': str(out / 'result.json'), 'ok': report['ok'],
                          'passed': report['passed'], 'total': report['total'], 'cleanup': report['cleanup']}), flush=True)
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

"""Verify coordinate scroll through the installed local HTTP and MCP endpoints."""
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import time
import traceback
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dv.app import App
from dv.client import load_config
from dv.entry.mcp import Entry
from verify_gui_verbs import PROC, state, visible_rect
from verify_input_verbs import InputFixture, U, wait_until


class Relay:
    def __init__(self, stream):
        self.stream = stream
        self.sequence = 0

    def rpc(self, method, params):
        self.sequence += 1
        message = dict(jsonrpc='2.0', id=self.sequence, method=method, params=params)
        self.stream.write((json.dumps(message) + '\n').encode())
        while line := self.stream.readline():
            response = json.loads(line)
            if response.get('id') == self.sequence:
                if 'error' in response:
                    raise RuntimeError(f'MCP error code {response["error"].get("code")}')
                return response['result']
        raise ConnectionError('MCP relay closed the connection')

    def call(self, verb, args):
        result = self.rpc('tools/call', {'name': 'dv', 'arguments': {'verb': verb, 'args': args}})
        receipt = result.get('structuredContent')
        if receipt is None:
            receipt = json.loads(next(item['text'] for item in result['content'] if item['type'] == 'text'))
        return None, receipt


def attach_right_list(fixture):
    target = fixture.handles['target']

    @PROC
    def proc(hwnd, msg, wp, lp):
        if msg != 0x8002:
            return fixture.proc(hwnd, msg, wp, lp)
        instance = C.windll.kernel32.GetModuleHandleW(None)
        right = U.CreateWindowExW(0, 'LISTBOX', '', 0x50A00001, 335, 120, 260, 90,
                                  target, None, instance, None)
        if right:
            fixture.handles['right_listbox'] = int(right)
            for index in range(100):
                text = C.create_unicode_buffer(f'right-row-{index:03d}')
                U.SendMessageW(right, 0x180, 0, C.addressof(text))
        return int(bool(right))

    fixture.nested_proc = proc  # Keep the callback alive until both HWNDs are destroyed.
    setter = U.SetWindowLongPtrW
    setter.argtypes = [W.HWND, C.c_int, C.c_void_p]
    setter.restype = C.c_ssize_t
    if not setter(target, -4, C.cast(proc, C.c_void_p)) or not U.SendMessageW(target, 0x8002, 0, 0):
        raise RuntimeError('second listbox creation failed')
    left = fixture.handles['listbox']
    U.MoveWindow.argtypes = [W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.BOOL]
    if not U.MoveWindow(left, 25, 120, 260, 90, True):
        raise RuntimeError('left listbox resize failed')
    return {'left': left, 'right': fixture.handles['right_listbox']}


def main():
    tag = uuid.uuid4().hex[:8]
    folder = ROOT / 'reports' / f'production-nested-scroll-{datetime.now():%Y%m%d-%H%M%S}-{tag}'
    folder.mkdir()
    path = folder / 'live.json'
    report = {'completed': False, 'cases': [], 'scope': 'local installed HTTP and authenticated MCP relay, owned Win32 LISTBOX controls'}
    fixture = None
    driver = None
    sessions = []
    original = U.GetForegroundWindow()
    cursor = W.POINT()
    cursor_captured = bool(U.GetCursorPos(C.byref(cursor)))

    def save():
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    def add_case(name, assertions, **evidence):
        report['cases'].append(dict(name=name, assertions=assertions, passed=all(assertions.values()), **evidence))
        save()

    try:
        key = load_config()['api_key']
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def request(route, body=None):
            req = urllib.request.Request('http://127.0.0.1:56202' + route,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={'X-API-Key': key, 'Content-Type': 'application/json'})
            try:
                with opener.open(req, timeout=35) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as response:
                return response.code, json.load(response)

        def http_call(verb, args):
            return request('/call', {'verb': verb, 'args': args})

        status, identity = request('/identity')
        if status != 200 or not identity.get('authenticated'):
            raise RuntimeError(f'production HTTP authentication failed ({status})')
        caller = identity['caller']
        fixture = InputFixture(tag)
        hwnd = fixture.handles['target']
        controls = attach_right_list(fixture)
        driver = App.from_config(ROOT / 'config.json').providers['cua']

        def positions():
            return {name: int(U.SendMessageW(handle, 0x18E, 0, 0)) for name, handle in controls.items()}

        def run_entry(entry, call):
            label = f'nested-scroll-{tag}-{entry}'
            caller_hash = hashlib.sha256(caller.encode()).hexdigest()[:24]
            # The relay normalizes the authenticated caller before MCP namespaces the label.
            relay_caller = re.sub(r'[^A-Za-z0-9_-]', '_', caller).strip('_')[:30] or 'relay'
            gateway_label = Entry(None, caller=relay_caller).session_for({'session': label}) if entry == 'mcp' else label
            label_hash = hashlib.sha256(gateway_label.encode()).hexdigest()[:16]
            session = f'dv-{caller_hash}-{label_hash}'
            sessions.append(session)
            scope = dict(provider='cua', pid=os.getpid(), window_id=f'w-{hwnd}', session=label)

            def test(name, foreground):
                other = 'right' if name == 'left' else 'left'
                before = positions()
                control_foreground = fixture.foreground('target' if foreground else 'control')
                if not control_foreground:
                    raise RuntimeError('could not focus the owned test window')
                left, top, width, height = state(controls[name])['rect']
                frame = visible_rect(hwnd)
                x = int(left + width / 2 - frame[0])
                y = int(top + height / 2 - frame[1])
                args = dict(scope, x=x, y=y, amount=3, direction='down', foreground=foreground)
                status, receipt = call('scroll', args)
                if foreground:
                    wait_until(lambda: positions()[name] > before[name])
                else:
                    time.sleep(0.25)
                after = positions()
                data = receipt.get('observed', {}).get('data', {})
                code = receipt.get('error', {}).get('code')
                checks = {'caller': receipt.get('caller') == caller, 'other_unchanged': after[other] == before[other]}
                if foreground:
                    checks.update(receipt_ok=receipt.get('ok') is True, target_moved=after[name] > before[name],
                                  foreground_delivery=data.get('delivery', {}).get('mode') == 'foreground')
                else:
                    checks.update(refused=receipt.get('ok') is False and code == 'needs_foreground',
                                  neither_moved=after == before,
                                  foreground_unchanged=U.GetForegroundWindow() == fixture.handles['control'])
                add_case(f'{entry}_{name}_{"foreground" if foreground else "background"}', checks,
                         before=before, after=after, xy=[x, y], status=status, receipt=receipt)

            for handle in controls.values():
                U.SendMessageW(handle, 0x197, 0, 0)
            test('left', False)
            # Capture the fixture in this caller's test session, as in the isolated baseline.
            fixture.foreground('target')
            payload = dict(window_id=hwnd, pid=os.getpid(), session=session,
                           include_screenshot=True, tree_format='elements')
            prime = driver.run_json(driver._argv('get_window_state', payload), timeout_s=25)
            report.setdefault('priming', {})[entry] = {
                'code': prime.get('code'), 'screenshot_present': bool(prime.get('screenshot_png_b64') or prime.get('screenshot')),
            }
            test('left', True)
            test('right', True)

        run_entry('http', http_call)
        with socket.create_connection(('127.0.0.1', 56201), timeout=35) as sock:
            with sock.makefile('rwb', buffering=0) as stream:
                stream.write(f'DV-RELAY 1 key={key}\n'.encode())
                relay = Relay(stream)
                relay.rpc('initialize', dict(protocolVersion='2024-11-05', capabilities={},
                                             clientInfo=dict(name='nested-scroll-acceptance', version='1')))
                run_entry('mcp', relay.call)
    except Exception:
        report['error'] = traceback.format_exc()
    finally:
        report['session_cleanup'] = {}
        for session in sessions:
            try:
                ended = driver.run_json(driver._argv('end_session', {'session': session}), timeout_s=15)
                report['session_cleanup'][session] = ended.get('active') is False
            except Exception:
                report['session_cleanup'][session] = False
        report['fixture_cleanup'] = fixture.close() if fixture else True
        if original and U.IsWindow(original):
            U.SetForegroundWindow(original)
        if cursor_captured:
            U.SetCursorPos(cursor.x, cursor.y)
        report['completed'] = True
        report['ok'] = ('error' not in report and len(report['cases']) == 6 and all(c['passed'] for c in report['cases'])
                        and report['fixture_cleanup'] and all(report['session_cleanup'].values()))
        save()
        print(json.dumps({'file': str(path), 'ok': report['ok'],
                          'cases': [(case['name'], case['passed']) for case in report['cases']]}))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

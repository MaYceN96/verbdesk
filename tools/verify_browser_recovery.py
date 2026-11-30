"""Exercise CUA session recovery against an isolated Chromium and loopback fixture."""
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import traceback
from typing import cast
from urllib.parse import urlsplit
from uuid import uuid4

import psutil

from verify_cua_recovery import App, CuaDriverProvider, Daemon, ROOT

PAGE = b'''<!doctype html><meta charset="utf-8"><title>CUA recovery fixture</title>
<label for="entry">Recovery field</label><input id="entry">
<script>
const input = document.querySelector('#entry');
function report() { navigator.sendBeacon(location.pathname + '/value', input.value); }
input.addEventListener('input', report);
report();
</script>'''


def main():
    tag = uuid4().hex[:8]
    folder = ROOT / 'reports' / f'browser-recovery-{datetime.now():%Y%m%d-%H%M%S}-{tag}'
    folder.mkdir()
    path = folder / 'result.json'
    report = {'completed': False, 'cases': [], 'receipts': {}, 'scope': 'isolated CUA daemon, isolated Chromium profiles and loopback page'}
    fixture_values = {'first': [], 'second': []}
    browser_processes = {}
    daemon = Daemon(folder, tag)
    trace = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path not in ('/first', '/second'):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(PAGE)))
            self.end_headers()
            self.wfile.write(PAGE)

        def do_POST(self):
            name = urlsplit(self.path).path.removesuffix('/value').lstrip('/')
            size = int(self.headers.get('Content-Length', 0))
            if name not in fixture_values or size > 256:
                self.send_error(400)
                return
            fixture_values[name].append(self.rfile.read(size).decode())
            self.send_response(204)
            self.end_headers()

    def save():
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    def check(name, assertions):
        report['cases'].append(dict(name=name, assertions=assertions, passed=all(assertions.values())))
        save()
        if not all(assertions.values()):
            raise RuntimeError(name)

    def wait_value(name, expected):
        for _ in range(50):
            if fixture_values[name] and fixture_values[name][-1] == expected:
                return True
            time.sleep(0.1)
        return False

    def remember(pid):
        try:
            root = psutil.Process(pid)
            for proc in [root, *root.children(recursive=True)]:
                browser_processes[proc.pid] = proc
        except psutil.NoSuchProcess:
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        report['daemon_health'] = daemon.start()['exit_code'] == 0
        provider = CuaDriverProvider(str(daemon.exe), socket=daemon.socket, timeout_s=25)
        app = App(providers={'cua': provider}, order=['cua']).for_caller('browser-recovery')
        provider = cast(CuaDriverProvider, app.providers['cua'])
        original = provider.run_json

        def traced(argv, timeout_s=None):
            payload = json.loads(argv[2])
            row = {'tool': argv[1], 'session': payload.get('session')}
            trace.append(row)
            try:
                result = original(argv, min(timeout_s or 25, 30))
            except Exception as error:
                row['error'] = str(error)
                raise
            row['code'] = result.get('code') or (result.get('refusal') or {}).get('code')
            return result

        provider.run_json = traced
        app.retry.max_attempts = 1

        def call(name, verb, **args):
            receipt = app.call(verb, provider='cua', session=tag, **args)
            report['receipts'][name] = receipt
            save()
            return receipt

        def data(receipt):
            return receipt.get('observed', {}).get('data', {})

        def require(receipt):
            if receipt.get('ok') is not True:
                raise RuntimeError(str(receipt.get('error')))
            return receipt

        def prepare(name):
            prepared = require(call(name + '_prepare', 'page_prepare', allow_launch=True, profile={'mode': 'isolated_new'}))
            pid = int(data(prepared)['prepared_pid'])
            remember(pid)
            for attempt in range(8):
                windows = []
                user = C.windll.user32

                @C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
                def collect(hwnd, _):
                    owner = W.DWORD()
                    user.GetWindowThreadProcessId(W.HWND(hwnd), C.byref(owner))
                    if owner.value == pid and user.IsWindowVisible(W.HWND(hwnd)):
                        windows.append(hwnd)
                    return True

                user.EnumWindows(collect, 0)
                if len(windows) == 1:
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError('isolated browser window not found')
            binding = require(call(name + '_bind', 'page_state', pid=pid, window_id=windows[0]))
            tab = data(binding)['tabs'][0]
            ids = {'target_id': data(binding)['target_id'], 'tab_id': tab['tab_id']}
            url = f'http://127.0.0.1:{server.server_port}/{name}'
            require(call(name + '_navigate', 'page_navigate', url=url, **ids))
            if not wait_value(name, ''):
                raise RuntimeError('initial page beacon missing')
            snapshot = require(call(name + '_snapshot', 'page_state', **ids))
            ref = next(item for item in snapshot['observed']['refs'] if item['role'] == 'input' and item['name'] == 'id=entry')
            remember(pid)
            return ids, ref, pid, url

        def write(name, ids, ref, text):
            return call(name, 'page_type', **ids, ref=ref['ref'], ref_version=ref['ref_version'], text=text, replace=True)

        first, old, pid, url = prepare('first')
        require(write('baseline_write', first, old, 'before-recovery'))
        check('baseline_browser_write', {'dom_readback': wait_value('first', 'before-recovery')})
        session = next(row['session'] for row in reversed(trace) if row['tool'] == 'get_browser_state')
        ended = daemon.raw('end_session', {'session': session})
        report['ended'] = ended
        trace_start = len(trace)
        old_state = call('old_binding_read', 'page_state', **first)
        recovery_trace = trace[trace_start:]
        report['browser_pids'] = [pid]
        check('ended_session_read_recovery', {
            'confirmed_end': ended['response'].get('active') is False,
            'same_session_restarted': any(row['tool'] == 'start_session' and row['session'] == session for row in recovery_trace),
            'safe_read_attempted': any(row['tool'] == 'get_browser_state' and row['session'] == session for row in recovery_trace),
            'previous_binding_unavailable': old_state.get('ok') is False,
        })
        trace_start = len(trace)
        refused = write('old_ref_write', first, old, 'stale-must-not-land')
        check('old_browser_ref_rejected', {
            'stale_ref': refused.get('error', {}).get('code') == 'stale_ref',
            'no_browser_type_dispatched': not any(row['tool'] == 'browser_type' for row in trace[trace_start:]),
            'dom_unchanged': fixture_values['first'] == ['', 'before-recovery'],
        })
        second, fresh, pid, url = prepare('second')
        report['browser_pids'].append(pid)
        written = write('fresh_ref_write', second, fresh, 'after-recovery')
        check('fresh_binding_write', {
            'new_version': fresh['ref_version'] > old['ref_version'],
            'receipt_ok': written.get('ok') is True,
            'dom_readback': wait_value('second', 'after-recovery'),
        })
        report['final_session_end'] = daemon.raw('end_session', {'session': session})
    except Exception:
        report['error'] = traceback.format_exc()
    finally:
        try:
            report['daemon_cleanup'] = daemon.close()
        except Exception:
            report['daemon_cleanup'] = False
            report['daemon_cleanup_error'] = traceback.format_exc()
        _, alive = psutil.wait_procs(list(browser_processes.values()), timeout=4)
        for proc in alive:
            try:
                proc.terminate()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(alive, timeout=4)
        report['browser_cleanup'] = {'verified': not alive, 'tracked_pids': sorted(browser_processes), 'remaining_pids': [proc.pid for proc in alive]}
        server.shutdown()
        server.server_close()
        report['dom_readback'] = fixture_values
        report['trace'] = trace
        report['completed'] = True
        report['ok'] = ('error' not in report and len(report['cases']) == 4 and all(case['passed'] for case in report['cases'])
                        and report['daemon_cleanup'] and report['browser_cleanup']['verified'])
        save()
        print(json.dumps({'report': str(path), 'ok': report['ok'], 'cases': [(case['name'], case['passed']) for case in report['cases']], 'error': report.get('error')}))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

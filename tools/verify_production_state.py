"""Installed verify_state positive/negative predicates via HTTP and MCP."""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import traceback
import urllib.request
import uuid
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dv.app import App
from dv.client import load_config
from dv.entry.mcp import Entry
from dv.providers.cua import CuaDriverProvider
from verify_gui_verbs import state
from verify_input_verbs import InputFixture, U
from verify_production_nested_scroll import Relay


def main():
    tag = uuid.uuid4().hex[:8]
    out = ROOT / 'reports' / f'production-state-{datetime.now():%Y%m%d-%H%M%S}-{tag}'
    out.mkdir()
    report = {'completed': False, 'cases': [], 'cleanup': {}}
    fixture = None
    driver = None
    sessions = []
    original = U.GetForegroundWindow()
    def save():
        (out / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        key = load_config()['api_key']
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def request(path, body=None):
            req = urllib.request.Request('http://127.0.0.1:56202' + path,
                    data=None if body is None else json.dumps(body).encode(),
                    headers={'X-API-Key': key, 'Content-Type': 'application/json'})
            with opener.open(req, timeout=35) as r:
                return r.status, json.load(r)
        code, identity = request('/identity')
        assert code == 200 and identity['authenticated']
        caller = identity['caller']
        code, health = request('/health')
        checks = {'http_200': code == 200,
                  'ad': health['providers']['ad']['ok'] is True,
                  'cua': health['providers']['cua']['ok'] is True,
                  'broker': health['elevation']['ok'] is True}
        report['cases'].append({'name': 'health', 'assertions': checks, 'passed': all(checks.values())})
        save()
        assert all(checks.values())
        fixture = InputFixture(tag)
        hwnd = fixture.handles['target']
        driver = App.from_config(ROOT / 'config.json').providers['cua']
        def run(entry, call):
            label = 'state-' + tag + '-' + entry
            relay_caller = re.sub(r'[^A-Za-z0-9_-]', '_', caller).strip('_')[:30] or 'relay'
            gateway_label = Entry(None, caller=relay_caller).session_for({'session': label}) if entry == 'mcp' else label
            effective = 'dv-' + hashlib.sha256(caller.encode()).hexdigest()[:24] + '-' + hashlib.sha256(gateway_label.encode()).hexdigest()[:16]
            sessions.append(effective)
            x, y, w, h = state(hwnd)['rect']
            for name, expect, satisfied in [
                ('positive', [{'window': {'exists': True}}], True),
                ('negative', [{'window': {'bounds': {'x': x, 'y': y, 'width': w + 500, 'height': h, 'tolerance_px': 0}}}], False),
            ]:
                code, receipt = call('verify_state', dict(provider='cua', pid=os.getpid(), window_id=hwnd,
                    session=label, expect=expect, stable_samples=2, timeout_ms=1700))
                d = receipt.get('observed', {}).get('data', {})
                checks = {'receipt_ok': receipt.get('ok') is True,
                          'predicate_status': d.get('status') == ('satisfied' if satisfied else 'unsatisfied'),
                          'verified_matches': receipt.get('verified') is satisfied,
                          'native_window_exists': bool(U.IsWindow(hwnd)),
                          'caller': receipt.get('caller') == caller}
                if satisfied:
                    checks['stable_samples'] = d.get('samples', 0) >= 2
                if entry == 'http':
                    checks['http_200'] = code == 200
                report['cases'].append({'name': entry + '_' + name, 'assertions': checks,
                                        'receipt': receipt, 'passed': all(checks.values())})
                save()
        run('http', lambda verb, args: request('/call', {'verb': verb, 'args': args}))
        with socket.create_connection(('127.0.0.1', 56201), timeout=35) as sock:
            with sock.makefile('rwb', buffering=0) as stream:
                stream.write(f'DV-RELAY 1 key={key}\n'.encode())
                relay = Relay(stream)
                relay.rpc('initialize', dict(protocolVersion='2024-11-05', capabilities={},
                    clientInfo=dict(name='state-acceptance', version='1')))
                run('mcp', relay.call)
    except Exception:
        report['error'] = traceback.format_exc()
    finally:
        for label in sessions:
            try:
                assert isinstance(driver, CuaDriverProvider)
                r = driver.run_json(driver._argv('end_session', {'session': label}), timeout_s=15)
                report['cleanup'][label] = r.get('active') is False
            except Exception:
                report['cleanup'][label] = False
        report['cleanup']['fixture'] = fixture.close() if fixture else True
        if original and U.IsWindow(original):
            U.SetForegroundWindow(original)
        report['completed'] = True
        report['passed'] = sum(c['passed'] for c in report['cases'])
        report['total'] = len(report['cases'])
        report['ok'] = ('error' not in report and report['total'] == 5 and report['passed'] == 5
                        and all(report['cleanup'].values()))
        save()
        print(json.dumps({'report': str(out / 'result.json'), 'ok': report['ok'],
                          'passed': report['passed'], 'total': report['total'], 'cleanup': report['cleanup']}))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

"""Exercise dialogs and real script calls through installed HTTP and MCP.

Only launches throwaway browsers; never attaches to an existing user profile.
Each run keeps its own results, page-side beacons, and cleanup assertions.
"""
from __future__ import annotations
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid

import psutil
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dv.app import App
from dv.client import load_config
from dv.entry.mcp import Entry
from verify_production_nested_scroll import Relay
from verify_browser_dialog_batch import DIALOGS_HTML, UNLOAD_HTML, DONE_HTML, data, locate_ref, find_dialog_id, data_url_path


def main():
    tag = uuid.uuid4().hex[:8]
    folder = ROOT / 'reports' / f'production-dialog-batch-{datetime.now():%Y%m%d-%H%M%S}-{tag}'
    folder.mkdir()
    path = folder / 'result.json'
    report = dict(completed=False, ok=False, scope='installed local authenticated HTTP and MCP relay; throwaway browsers and loopback pages', cases=[], entries={}, cleanup={})
    sessions = []
    tracked = {}
    driver = None
    events = []
    lock = threading.Lock()

    def save():
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def handle(self):
            try:
                super().handle()
            except (ConnectionResetError, BrokenPipeError):
                pass
        def do_GET(self):
            route = self.path.split('?', 1)[0]
            body = {'/dialogs': DIALOGS_HTML, '/unload': UNLOAD_HTML, '/done': DONE_HTML}.get(route)
            if body is None:
                self.send_error(404)
                return
            # Page-side state is reported independently of the provider snapshot.
            body += b'''<script>
function beacon(value){navigator.sendBeacon('/event',JSON.stringify({path:location.pathname,value:value}));}
beacon('loaded');
const out=document.querySelector('#out');
if(out)new MutationObserver(()=>beacon(out.textContent)).observe(out,{childList:true,subtree:true,characterData:true});
</script>'''
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            size = int(self.headers.get('Content-Length', 0))
            if self.path != '/event' or not 0 < size <= 512:
                self.send_error(400)
                return
            item = json.loads(self.rfile.read(size))
            with lock:
                events.append(item)
            self.send_response(204)
            self.end_headers()

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'

    def remember(pid):
        try:
            root = psutil.Process(pid)
            for p in [root, *root.children(recursive=True)]:
                tracked[p.pid] = p
        except psutil.NoSuchProcess:
            pass

    def wait_event(start, route, value):
        for _ in range(50):
            with lock:
                found = any(e.get('path') == route and e.get('value') == value for e in events[start:])
            if found:
                return True
            time.sleep(.1)
        return False

    def record(entry, name, checks, **evidence):
        row = dict(entry=entry, name=name, assertions=checks, passed=bool(checks) and all(checks.values()), **evidence)
        report['cases'].append(row)
        save()
        print(json.dumps(dict(entry=entry, case=name, passed=row['passed'])), flush=True)
        if not row['passed']:
            raise AssertionError(f'{entry}/{name}')

    try:
        cfg = load_config()
        key = cfg['api_key']
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def request(route, body=None):
            req = urllib.request.Request('http://127.0.0.1:56202' + route, data=None if body is None else json.dumps(body).encode(), headers={'X-API-Key': key, 'Content-Type': 'application/json'})
            try:
                with opener.open(req, timeout=150) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as response:
                return response.code, json.load(response)
        def http_call(verb, args):
            return request('/call', {'verb': verb, 'args': args})
        status, identity = request('/identity')
        if status != 200 or identity.get('authenticated') is not True:
            raise RuntimeError(f'HTTP identity check failed: {status}')
        caller = identity['caller']
        report['authentication'] = dict(http_status=status, authenticated=True)
        driver = App.from_config(ROOT / 'config.json').providers['cua']

        def run_entry(entry, transport):
            label = f'dialog-batch-{tag}-{entry}'
            relay_caller = re.sub(r'[^A-Za-z0-9_-]', '_', caller).strip('_')[:30] or 'relay'
            gateway_label = Entry(None, caller=relay_caller).session_for({'session': label}) if entry == 'mcp' else label
            session = 'dv-' + hashlib.sha256(caller.encode()).hexdigest()[:24] + '-' + hashlib.sha256(gateway_label.encode()).hexdigest()[:16]
            sessions.append(session)
            meta = report['entries'][entry] = dict(calls=0, identity_matches=True, transport_statuses=[], browser_pid=None)
            def call(verb, **kw):
                status, receipt = transport(verb, dict(provider='cua', session=label, **kw))
                meta['calls'] += 1
                if status is not None and status not in meta['transport_statuses']:
                    meta['transport_statuses'].append(status)
                meta['identity_matches'] &= receipt.get('caller') == caller
                if receipt.get('ok') is not True:
                    save()
                    err = receipt.get('error') or {}
                    raise RuntimeError(f'{entry}/{verb}: {err.get("code")}: {err.get("message")}')
                if receipt.get('caller') != caller or (status is not None and status != 200):
                    raise AssertionError(f'{entry} identity/status mismatch')
                return receipt
            health = call('provider.health')
            meta['provider_health_ok'] = health.get('ok') is True
            prepared = call('page_prepare', allow_launch=True, profile={'mode': 'isolated_new'})
            pid = int(data(prepared)['prepared_pid'])
            meta['browser_pid'] = pid
            remember(pid)
            user = C.WinDLL('user32', use_last_error=True)
            user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
            user.IsWindowVisible.argtypes = [W.HWND]
            windows = []
            @C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
            def collect(hwnd, _):
                owner = W.DWORD()
                user.GetWindowThreadProcessId(hwnd, C.byref(owner))
                if owner.value == pid and user.IsWindowVisible(hwnd):
                    windows.append(int(hwnd))
                return True
            for _ in range(40):
                windows.clear()
                user.EnumWindows(collect, 0)
                if len(windows) == 1:
                    break
                time.sleep(.25)
            if len(windows) != 1:
                raise RuntimeError('owned browser window not uniquely identified')
            binding = call('page_state', pid=pid, window_id=windows[0])
            ids = dict(target_id=data(binding)['target_id'], tab_id=data(binding)['tabs'][0]['tab_id'])
            def state():
                return call('page_state', **ids, snapshot_format='semantic_v2')
            def click(name):
                ref = locate_ref(state(), name)
                return call('page_click', **ids, ref=ref['ref'], ref_version=ref['ref_version'])
            def resolve(action, text=None):
                inspected = call('page_dialog', **ids, action='inspect')
                did = find_dialog_id(inspected)
                if not did:
                    raise AssertionError('current dialog_id missing')
                kwargs = dict(ids, action=action, dialog_id=did)
                if text is not None:
                    kwargs['prompt_text'] = text
                resolved = call('page_dialog', **kwargs)
                return bool(did) and resolved.get('ok') is True
            start = len(events)
            call('page_navigate', **ids, url=base + '/dialogs')
            record(entry, 'fixture_ready', dict(provider_health=meta['provider_health_ok'], loaded_beacon=wait_event(start, '/dialogs', 'loaded'), bound_state=state().get('ok') is True))
            for name, button, action, text, expected in [
                ('alert_accept','trigger-alert','accept',None,'alert:closed'),
                ('confirm_accept','trigger-confirm-accept','accept',None,'confirm:true'),
                ('confirm_dismiss','trigger-confirm-dismiss','dismiss',None,'confirm:false'),
                ('prompt_accept','trigger-prompt-accept','accept','dv-production-prompt','prompt:dv-production-prompt'),
                ('prompt_dismiss','trigger-prompt-dismiss','dismiss',None,'prompt:null')]:
                start = len(events)
                clicked = click(button)
                resolved = resolve(action, text)
                after = state()
                record(entry, name, dict(click_ok=clicked.get('ok') is True, current_id_resolved=resolved, independent_page_beacon=wait_event(start, '/dialogs', expected), page_readable=after.get('ok') is True))
            start = len(events)
            call('page_navigate', **ids, url=base + '/unload')
            if not wait_event(start, '/unload', 'loaded'):
                raise AssertionError('unload fixture load missing')
            click('leave-page')
            dismissed = resolve('dismiss')
            after = state()
            record(entry,'beforeunload_dismiss',dict(resolved=dismissed, source_page_retained=data_url_path(after)=='/unload'))
            start = len(events)
            click('leave-page')
            accepted = resolve('accept')
            after = state()
            record(entry,'beforeunload_accept',dict(resolved=accepted, destination_url=data_url_path(after)=='/done', independent_destination_load=wait_event(start,'/done','loaded')))
            scripted = call('batch_script', script='const w=await cua.listWindows();return {isArray:Array.isArray(w),count:Array.isArray(w)?w.length:null};')
            sd = data(scripted)
            value = sd.get('value') or {}
            log = sd.get('calls') or sd.get('call_log') or []
            record(entry,'batch_script_driver_call',dict(returned_array_shape=value.get('isArray') is True, returned_count=isinstance(value.get('count'),int), real_driver_calls=sd.get('driver_calls')==1, call_log_present=isinstance(log,list) and len(log)==1), driver_calls=sd.get('driver_calls'), call_log=log)
            remember(pid)
            ended = driver.run_json(driver._argv('end_session', {'session':session}),timeout_s=25)
            meta['session_ended'] = ended.get('active') is False
            _, alive = psutil.wait_procs([p for p in tracked.values() if p.pid==pid or p.is_running()],timeout=5)
            meta['owned_root_exited'] = not psutil.pid_exists(pid)
            if not meta['session_ended'] or not meta['owned_root_exited']:
                raise AssertionError('entry session/browser cleanup incomplete')
            meta['completed'] = True
            save()

        for entry in ('http','mcp'):
            try:
                if entry == 'http':
                    run_entry(entry,http_call)
                else:
                    with socket.create_connection(('127.0.0.1',56201),timeout=150) as sock:
                        with sock.makefile('rwb',buffering=0) as stream:
                            stream.write(f'DV-RELAY 1 key={key}\n'.encode())
                            relay=Relay(stream)
                            relay.rpc('initialize',dict(protocolVersion='2024-11-05',capabilities={},clientInfo=dict(name='dialog-batch-acceptance',version='1')))
                            run_entry(entry,relay.call)
            except Exception:
                report['entries'].setdefault(entry,{})['error']=traceback.format_exc(limit=5)
                save()
    except Exception:
        report['error']=traceback.format_exc(limit=5)
    finally:
        for session in sessions:
            try:
                end=driver.run_json(driver._argv('end_session',{'session':session}),timeout_s=25)
                report['cleanup'][session]=end.get('active') is False
            except Exception:
                report['cleanup'][session]=False
        _,alive=psutil.wait_procs(list(tracked.values()),timeout=5)
        for p in alive:
            try:p.terminate()
            except psutil.NoSuchProcess:pass
        _,alive=psutil.wait_procs(alive,timeout=5)
        for p in alive:
            try:p.kill()
            except psutil.NoSuchProcess:pass
        _,alive=psutil.wait_procs(alive,timeout=5)
        report['cleanup']['owned_processes_gone']=not alive
        server.shutdown();server.server_close();thread.join(3)
        report['cleanup']['fixture_server_closed']=not thread.is_alive()
        report['completed']=True
        report['passed']=sum(c['passed'] for c in report['cases'])
        report['total']=len(report['cases'])
        report['ok']=('error' not in report and report['total']==18 and report['passed']==18 and all(report['cleanup'].values()) and all(report['entries'].get(e,{}).get('completed') for e in ('http','mcp')))
        save()
        print(json.dumps(dict(report=str(path),ok=report['ok'],passed=report['passed'],total=report['total'],entry_errors={e:v.get('error') for e,v in report['entries'].items() if v.get('error')})),flush=True)
    return 0 if report['ok'] else 1

if __name__=='__main__':
    raise SystemExit(main())

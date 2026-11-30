"""Check browser downloads through installed HTTP/MCP without user profiles."""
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
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dv.app import App
from dv.client import load_config
from dv.entry.mcp import Entry
from verify_production_nested_scroll import Relay
from verify_browser_dialog_batch import data,locate_ref


def main():
    tag=uuid.uuid4().hex[:8]
    folder=ROOT/'reports'/f'production-download-{datetime.now():%Y%m%d-%H%M%S}-{tag}'
    folder.mkdir()
    path=folder/'result.json'
    report=dict(completed=False,ok=False,scope='installed authenticated local HTTP/MCP; isolated browsers; loopback attachment',entries={},cleanup={})
    payload=('desktop-verbs download acceptance '+tag+'\n').encode()+bytes(range(256))*16
    expected_hash=hashlib.sha256(payload).hexdigest()
    report['fixture']=dict(bytes=len(payload),sha256=expected_hash)
    requests=[]
    tracked={}
    sessions=[]
    driver=None
    def save():path.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def handle(self):
            try:super().handle()
            except (BrokenPipeError,ConnectionResetError):pass
        def do_GET(self):
            route=self.path.split('?',1)[0]
            if route=='/':
                body=b'<!doctype html><title>Owned download fixture</title><a id="download" href="/payload" download="dv-acceptance.bin" aria-label="download-fixture">Download fixture</a>'
                mime='text/html; charset=utf-8'
            elif route=='/payload':
                body=payload;mime='application/octet-stream'
                requests.append(time.monotonic())
            else:self.send_error(404);return
            self.send_response(200)
            self.send_header('Content-Type',mime)
            self.send_header('Content-Length',str(len(body)))
            if route=='/payload':self.send_header('Content-Disposition','attachment; filename="dv-acceptance.bin"')
            self.end_headers();self.wfile.write(body)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    def remember(pid):
        try:
            root=psutil.Process(pid)
            for p in [root,*root.children(recursive=True)]:tracked[p.pid]=p
        except psutil.NoSuchProcess:pass
    try:
        key=load_config()['api_key']
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def request(route,body=None):
            req=urllib.request.Request('http://127.0.0.1:56202'+route,data=None if body is None else json.dumps(body).encode(),headers={'X-API-Key':key,'Content-Type':'application/json'})
            try:
                with opener.open(req,timeout=150) as response:return response.status,json.load(response)
            except urllib.error.HTTPError as response:return response.code,json.load(response)
        status,identity=request('/identity')
        assert status==200 and identity.get('authenticated') is True,'HTTP authentication failed'
        caller=identity['caller'];report['authenticated']=True
        driver=App.from_config(ROOT/'config.json').providers['cua']
        def http_call(verb,args):return request('/call',dict(verb=verb,args=args))
        def run_entry(entry,transport):
            meta=report['entries'][entry]=dict(completed=False,checks={},receipts=[])
            dest=(folder/entry).resolve();dest.mkdir()
            label=f'download-{tag}-{entry}'
            relay_caller=re.sub(r'[^A-Za-z0-9_-]','_',caller).strip('_')[:30] or 'relay'
            gateway_label=Entry(None,caller=relay_caller).session_for({'session':label}) if entry=='mcp' else label
            session='dv-'+hashlib.sha256(caller.encode()).hexdigest()[:24]+'-'+hashlib.sha256(gateway_label.encode()).hexdigest()[:16]
            sessions.append(session)
            def call(verb,**kw):
                status,r=transport(verb,dict(provider='cua',session=label,**kw))
                meta['receipts'].append(dict(verb=verb,status=status,ok=r.get('ok'),error=r.get('error')))
                save()
                assert r.get('caller')==caller,'authenticated caller mismatch'
                assert status is None or status==200,'HTTP request failed'
                return r
            def require(r):
                if r.get('ok') is not True:raise RuntimeError(str(r.get('error')))
                return r
            health=require(call('provider.health'))
            prepared=require(call('page_prepare',allow_launch=True,profile={'mode':'isolated_new'}))
            pid=int(data(prepared)['prepared_pid']);meta['browser_pid']=pid;remember(pid)
            user=C.WinDLL('user32',use_last_error=True)
            user.GetWindowThreadProcessId.argtypes=[W.HWND,C.POINTER(W.DWORD)];user.IsWindowVisible.argtypes=[W.HWND]
            windows=[]
            @C.WINFUNCTYPE(W.BOOL,W.HWND,W.LPARAM)
            def collect(hwnd,_):
                owner=W.DWORD();user.GetWindowThreadProcessId(hwnd,C.byref(owner))
                if owner.value==pid and user.IsWindowVisible(hwnd):windows.append(int(hwnd))
                return True
            for _ in range(40):
                windows.clear();user.EnumWindows(collect,0)
                if len(windows)==1:break
                time.sleep(.25)
            assert len(windows)==1,'browser window ambiguous'
            binding=require(call('page_state',pid=pid,window_id=windows[0]))
            ids=dict(target_id=data(binding)['target_id'],tab_id=data(binding)['tabs'][0]['tab_id'])
            require(call('page_navigate',**ids,url=f'http://127.0.0.1:{server.server_port}/'))
            snapshot=require(call('page_state',**ids,snapshot_format='semantic_v2'))
            ref=locate_ref(snapshot,'download-fixture')
            before=len(requests)
            receipt=call('page_download',**ids,ref=ref['ref'],ref_version=ref['ref_version'],destination_root=str(dest))
            meta['download_result']=dict(ok=receipt.get('ok'),error=receipt.get('error'),data=data(receipt))
            # No automatic retry: a lost receipt may already have created a file.
            for _ in range(100):
                files=[p for p in dest.rglob('*') if p.is_file()]
                if files and all(not p.name.endswith(('.crdownload','.tmp')) for p in files):break
                if receipt.get('ok') is not True:break
                time.sleep(.1)
            files=[p for p in dest.rglob('*') if p.is_file()]
            matches=[p for p in files if p.read_bytes()==payload]
            meta['files']=[dict(relative_path=str(p.relative_to(folder)),bytes=p.stat().st_size,sha256=hashlib.sha256(p.read_bytes()).hexdigest()) for p in files]
            meta['checks']=dict(provider_healthy=health.get('ok') is True,receipt_ok=receipt.get('ok') is True,one_download_file=len(files)==1,content_identical=len(matches)==1,hash_matches=len(files)==1 and hashlib.sha256(files[0].read_bytes()).hexdigest()==expected_hash,within_destination=all(p.resolve().is_relative_to(dest) for p in files),server_served_download=len(requests)>before)
            meta['completed']=True;meta['passed']=all(meta['checks'].values());remember(pid);save()
            print(json.dumps(dict(entry=entry,passed=meta['passed'],checks=meta['checks'],error=receipt.get('error'))),flush=True)
        for entry in ('http','mcp'):
            try:
                if entry=='http':run_entry(entry,http_call)
                else:
                    with socket.create_connection(('127.0.0.1',56201),timeout=150) as sock:
                        with sock.makefile('rwb',buffering=0) as stream:
                            stream.write(f'DV-RELAY 1 key={key}\n'.encode());relay=Relay(stream)
                            relay.rpc('initialize',dict(protocolVersion='2024-11-05',capabilities={},clientInfo=dict(name='download-acceptance',version='1')))
                            run_entry(entry,relay.call)
            except Exception:
                report['entries'].setdefault(entry,{})['error']=traceback.format_exc(limit=5);save()
    except Exception:report['error']=traceback.format_exc(limit=5)
    finally:
        for session in sessions:
            try:
                end=driver.run_json(driver._argv('end_session',{'session':session}),timeout_s=25)
                report['cleanup'][session]=end.get('active') is False
            except Exception:report['cleanup'][session]=False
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
        report['ok']='error' not in report and all(report['entries'].get(e,{}).get('passed') for e in ('http','mcp')) and all(report['cleanup'].values())
        save();print(json.dumps(dict(report=str(path),ok=report['ok'],cleanup=report['cleanup'])),flush=True)
    return 0 if report['ok'] else 1

if __name__=='__main__':raise SystemExit(main())

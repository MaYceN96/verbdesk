"""Live first-acceptance probes; no user pages or production policy changes."""
from verify_input_verbs import InputFixture, U, W, C, state, selection, wait_until
from verify_browser_dialog_batch import data
from dv.app import App
from dv.client import load_config
from dv.providers.cua import CuaDriverProvider
from typing import Any
from pathlib import Path
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from PIL import ImageGrab
import hashlib, json, os, threading, time, traceback, urllib.request, urllib.error, uuid
import psutil

ROOT = Path(__file__).resolve().parents[1]
VERBS = 'status permissions skills verify_state click click_at page_click_at cursor_overlay'.split()


def main():
    tag = uuid.uuid4().hex[:8]
    out = ROOT/'reports'/f'first-verb-gaps-{datetime.now():%Y%m%d-%H%M%S}-{tag}'
    out.mkdir()
    path = out/'result.json'
    report: dict[str, Any] = dict(completed=False, cases={}, cleanup={}, health={})
    def save():
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    def case(verb, route, fn):
        evidence = {}
        try:
            checks = fn(evidence)
        except Exception:
            checks = {}; evidence['error'] = traceback.format_exc(limit=5)
        passed = bool(checks) and all(checks.values())
        report['cases'][verb] = dict(route=route, passed=passed, checks=checks, evidence=evidence)
        save(); print(verb, passed, evidence.get('error',''), flush=True)
    app = App.from_config(ROOT/'config.json'); app.retry.max_attempts = 1
    key = load_config()['api_key']
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    label = 'first-verbs-'+tag
    def req(path, body=None):
        q = urllib.request.Request('http://127.0.0.1:56202'+path, data=None if body is None else json.dumps(body).encode(), headers={'X-API-Key':key, 'Content-Type':'application/json'})
        with opener.open(q, timeout=100) as f:
            assert f.status == 200
            return json.load(f)
    identity = req('/identity'); assert identity.get('authenticated') is True
    caller = identity['caller']
    def call(verb, provider='ad', **args):
        r = req('/call', dict(verb=verb, args=dict(provider=provider, session=label, **args)))
        assert r.get('caller') == caller
        return r
    def compact(e,r):
        e.update(ok=r.get('ok'), verified=r.get('verified'), error=r.get('error'))
        return r.get('ok') is True
    def local(verb, **args): return app.call(verb, provider='ad', **args)
    fixture = browser = server = thread = None
    owned = []; cua_used = False
    cursor = W.POINT(); U.GetCursorPos(C.byref(cursor)); old_fg = U.GetForegroundWindow()
    try:
        for provider in ('ad','cua'):
            r=call('provider.health',provider); report['health'][provider] = r.get('ok') is True
        status = {}
        def meta(e,v):
            r = call(v, **({'topic':'windows'} if v=='skills' else {})); ok=compact(e,r); d=data(r)
            if v=='status':
                status.update(d); e.update(platform=d.get('platform'),version=d.get('version'))
                return dict(receipt=ok, windows=d.get('platform')=='windows', version=d.get('version')=='1.2.0', surfaces='window' in d.get('supported_surfaces',[]))
            if v=='permissions':
                e['states'] = d
                return dict(receipt=ok, matches_status=d==status.get('permissions'), windows_automation=d.get('automation',{}).get('state')=='not_required', accessibility=d.get('accessibility',{}).get('state')=='granted')
            content=d.get('content',''); e.update(skill=d.get('skill'),chars=len(content))
            return dict(receipt=ok, windows_guide=d.get('skill')=='agent-desktop-windows' and '# agent-desktop-windows' in content, has_reference='references/shell-and-overlay.md' in content)
        for v in ('status','permissions','skills'): case(v,'installed HTTP',lambda e,v=v:meta(e,v))
        fixture = InputFixture(tag)
        h=fixture.handles['target']; edit=fixture.handles['edit']; listing=fixture.handles['listbox']; wid='w-'+str(h)
        def verify(e):
            nonlocal cua_used
            cua_used=True
            args=dict(pid=os.getpid(),window_id=h,stable_samples=2,timeout_ms=1700)
            positive=[{'window':{'exists':True}}]
            baseline=call('verify_state','cua',expect=positive,**args)
            e['installed']=dict(ok=baseline.get('ok'),error=baseline.get('error'))
            def probe(expect): return app.call('verify_state',provider='cua',session='repo-'+label,expect=expect,**args)
            a=probe(positive)
            e['positive']=data(a); ok=compact(e,a)
            x,y,w,ht=state(h)['rect']
            b=probe([{'window':{'bounds':dict(x=x,y=y,width=w+500,height=ht,tolerance_px=0)}}])
            e['negative']=dict(ok=b.get('ok'),data=data(b),error=b.get('error')); e['native_rect']=[x,y,w,ht]
            e['negative']['verified']=b.get('verified')
            return dict(receipt=ok, native_window=bool(U.IsWindow(h)),
                        positive=a.get('verified') is True and data(a).get('status')=='satisfied' and data(a).get('samples',0)>=2,
                        negative=b.get('ok') is True and b.get('verified') is False and data(b).get('status')=='unsatisfied')
        case('verify_state','repository App.call; installed result captured separately',verify)
        def click(e):
            results=[]; e['runs']=results
            for n in (1,2,3):
                U.SendMessageW(listing,0x186,-1,0)
                snap=call('snapshot',window_id=wid,interactive_only=False,compact=False)
                refs=[x for x in snap.get('observed',{}).get('refs',[]) if x.get('name')==f'dv-row-{n:03}']
                assert len(refs)==1, 'expected unique fixture row'
                p=refs[0]; before=U.SendMessageW(listing,0x188,0,0)
                r=call('click',window_id=wid,ref=p['ref'],ref_version=p['ref_version'])
                wait_until(lambda:U.SendMessageW(listing,0x188,0,0)==n)
                results.append(dict(ok=r.get('ok'),error=r.get('error'),before=before,after=U.SendMessageW(listing,0x188,0,0),expected=n))
            return dict(three_native_selections=all(t['ok'] and t['before']==-1 and t['after']==t['expected'] for t in results))
        case('click','installed HTTP',click)
        def click_at(e):
            x,y,_,_=state(edit)['rect']; x+=90; y+=18
            headless=call('click_at',window_id=wid,x=x,y=y)
            e['installed']=dict(ok=headless.get('ok'),error=headless.get('error'))
            U.WindowFromPoint.argtypes=[W.POINT]; U.WindowFromPoint.restype=W.HWND
            assert fixture.foreground('target'), 'fixture could not acquire foreground'
            results=[]; e['runs']=results
            app.providers['ad'].headed=True
            try:
                for _ in range(3):
                    time.sleep(U.GetDoubleClickTime()/1000+.10)
                    U.SendMessageW(edit,0xB1,0,0)
                    assert U.GetForegroundWindow()==h and U.WindowFromPoint(W.POINT(x,y))==edit, 'unsafe click target'
                    r=local('click_at',window_id=wid,x=x,y=y)
                    wait_until(lambda:selection(edit)[0]>0)
                    results.append(dict(ok=r.get('ok'),error=r.get('error'),selection=selection(edit)))
            finally: app.providers['ad'].headed=False
            return dict(three_native_caret_moves=all(t['ok'] and t['selection'][0]==t['selection'][1]>0 for t in results))
        case('click_at','repository App.call, explicitly headed; installed rejection captured',click_at)
        def overlay(e):
            # Installed shared caller cannot own lifecycle; use a dedicated local AD session.
            assert fixture.foreground('target')
            x,y,w,ht=state(edit)['rect']; x+=90; y+=18; U.SetCursorPos(x,y)
            work=W.RECT()
            assert U.SystemParametersInfoW(0x30,0,C.byref(work),0)
            cx=(work.left+work.right)//2; cy=(work.top+work.bottom)//2
            box=(cx-120,cy-100,cx+200,cy+125)
            def grab(): return ImageGrab.grab(bbox=box,include_layered_windows=True)
            def rgb(im): return sum(1 for r,g,b in im.convert('RGB').get_flattened_data() if r>225 and g<35 and b>200)
            s=local('session_start',name=label); assert s.get('ok'), s.get('error'); sid=data(s).get('session_id'); assert sid
            try:
                base=grab(); r=local('cursor_overlay',session=sid,label='DV test',fill='#FF00FF'); compact(e,r); e['enabled']=data(r)
                counts=[]; best=None
                for _ in range(18):
                    im=grab(); counts.append(rgb(im));
                    if best is None or rgb(im)>rgb(best): best=im
                    time.sleep(.05)
                d=local('cursor_overlay',session=sid,enable=False); e['disabled']=data(d)
                gone=wait_until(lambda:rgb(grab())<=rgb(base)+3)
                if max(counts)>rgb(base)+8:
                    base.save(out/'overlay-before.png'); best.save(out/'overlay-enabled.png'); grab().save(out/'overlay-after.png')
                e['pixels']=dict(before=rgb(base),peak=max(counts),after=rgb(grab()))
                return dict(receipt=r.get('ok') is True, pixels_appeared=max(counts)>rgb(base)+8, pixels_removed=gone, disabled=d.get('ok') is True)
            finally:
                end=local('session_end',session_id=sid); report['cleanup']['overlay_session_ended']=end.get('ok') is True
        previous_home=os.environ.get('AGENT_DESKTOP_HOME')
        os.environ['AGENT_DESKTOP_HOME']=str(out/'ad-state')
        try: case('cursor_overlay','repository App.call, dedicated AD session and state directory',overlay)
        finally:
            if previous_home is None: os.environ.pop('AGENT_DESKTOP_HOME',None)
            else: os.environ['AGENT_DESKTOP_HOME']=previous_home
        def page(e):
            nonlocal browser,server,thread,cua_used,owned
            events=[]
            class Handler(BaseHTTPRequestHandler):
                def log_message(self,*args): pass
                def do_GET(self):
                    body=b'<style>body{margin:0}button{position:absolute;left:32px;top:32px;width:180px;height:100px}</style><button onclick="navigator.sendBeacon(\'/hit\',String(++n))">Fixture</button><script>let n=0;navigator.sendBeacon("/ready","0")</script>'
                    self.send_response(200); self.send_header('Content-Type','text/html');self.end_headers();self.wfile.write(body)
                def do_POST(self):
                    if self.path in ('/hit','/ready'):
                        events.append((self.path,self.rfile.read(min(16,int(self.headers.get('Content-Length','0')))).decode()))
                    self.send_response(204);self.end_headers()
            server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            cua_used=True
            r=call('page_prepare','cua',allow_launch=True,profile={'mode':'isolated_new'}); assert r.get('ok'),r.get('error')
            browser=psutil.Process(int(data(r)['prepared_pid'])); owned=[browser,*browser.children(recursive=True)]
            e['pid']=browser.pid
            wins=[]
            @C.WINFUNCTYPE(W.BOOL,W.HWND,W.LPARAM)
            def enum(hwnd,_):
                pid=W.DWORD();U.GetWindowThreadProcessId(hwnd,C.byref(pid))
                if pid.value==browser.pid and U.IsWindowVisible(hwnd): wins.append(int(hwnd))
                return True
            def ready_window():
                wins.clear();U.EnumWindows(enum,0); return len(wins)==1
            assert wait_until(ready_window,10), 'owned browser HWND unavailable'
            b=call('page_state','cua',pid=browser.pid,window_id=wins[0]);d=data(b)
            ids=dict(target_id=d['target_id'],tab_id=d['tabs'][0]['tab_id'])
            nav=call('page_navigate','cua',**ids,url=f'http://127.0.0.1:{server.server_port}/'); assert nav.get('ok'),nav.get('error')
            assert wait_until(lambda:('/ready','0') in events,5)
            hits=[]; e['runs']=hits
            for n in (1,2,3):
                r=call('page_click_at','cua',**ids,x=100,y=70)
                wait_until(lambda:('/hit',str(n)) in events,4)
                hits.append(dict(ok=r.get('ok'),error=r.get('error'),independent_hit=('/hit',str(n)) in events))
            e['beacons']=events
            return dict(three_hits=all(t['ok'] and t['independent_hit'] for t in hits), exact_count=[v for p,v in events if p=='/hit']==['1','2','3'])
        case('page_click_at','installed HTTP, isolated browser',page)
    finally:
        if browser and browser.is_running(): owned += browser.children(recursive=True)
        if cua_used:
            try:
                sid='dv-'+hashlib.sha256(caller.encode()).hexdigest()[:24]+'-'+hashlib.sha256(label.encode()).hexdigest()[:16]
                p=app.providers['cua']
                assert isinstance(p,CuaDriverProvider)
                for name, value in [('cua_session_ended',sid),('repo_cua_session_ended','repo-'+label)]:
                    report['cleanup'][name]=p.run_json(p._argv('end_session',{'session':value}),timeout_s=25).get('active') is False
            except Exception: report['cleanup']['cua_session_ended']=False
        _,alive=psutil.wait_procs(list({p.pid:p for p in owned}.values()),timeout=5)
        for p in alive:
            try:p.terminate()
            except psutil.NoSuchProcess:pass
        _,alive=psutil.wait_procs(alive,timeout=5)
        report['cleanup']['owned_browser_gone']=not alive
        if server:
            server.shutdown();server.server_close();thread.join(4)
            report['cleanup']['fixture_http_closed']=not thread.is_alive()
        report['cleanup']['native_fixture_closed']=fixture.close() if fixture else True
        if old_fg and U.IsWindow(old_fg): U.SetForegroundWindow(old_fg)
        U.SetCursorPos(cursor.x,cursor.y)
        report['completed']=True
        report['passed']=sum(c['passed'] for c in report['cases'].values())
        report['ok']=set(report['cases'])==set(VERBS) and report['passed']==len(VERBS) and all(report['cleanup'].values()) and all(report['health'].values())
        save();print(path,report['passed'],len(VERBS),report['cleanup'],flush=True)
    return 0 if report['ok'] else 1


if __name__=='__main__': raise SystemExit(main())

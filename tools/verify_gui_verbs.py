"""Isolated live acceptance for screenshot/wait/window/batch adapter paths.

Only creates and changes owned Win32 windows. Every run gets its own report
folder; assertion failures yield exit 1, including cleanup and health failures.
"""
from __future__ import annotations

import argparse
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
import json
from pathlib import Path
import sys
import threading
import time
import traceback
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dv.app import App
from PIL import Image

U = C.WinDLL('user32', use_last_error=True)
K = C.WinDLL('kernel32', use_last_error=True)
LRESULT = C.c_ssize_t
PROC = C.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

class WC(C.Structure):
    _fields_ = [('style', W.UINT), ('proc', PROC), ('clsExtra', C.c_int),
                ('wndExtra', C.c_int), ('instance', W.HINSTANCE), ('icon', W.HICON),
                ('cursor', W.HANDLE), ('background', W.HBRUSH),
                ('menu', W.LPCWSTR), ('name', W.LPCWSTR)]

for name, args, ret in [
    ('CreateWindowExW', [W.DWORD,W.LPCWSTR,W.LPCWSTR,W.DWORD,C.c_int,C.c_int,C.c_int,C.c_int,W.HWND,W.HMENU,W.HINSTANCE,W.LPVOID], W.HWND),
    ('DefWindowProcW', [W.HWND,W.UINT,W.WPARAM,W.LPARAM], LRESULT),
    ('GetForegroundWindow', [], W.HWND), ('SetForegroundWindow',[W.HWND],W.BOOL),
    ('IsWindow',[W.HWND],W.BOOL), ('IsIconic',[W.HWND],W.BOOL), ('IsZoomed',[W.HWND],W.BOOL),
    ('GetWindowRect',[W.HWND,C.POINTER(W.RECT)],W.BOOL),
    ('SetWindowTextW',[W.HWND,W.LPCWSTR],W.BOOL),
    ('SendMessageTimeoutW',[W.HWND,W.UINT,W.WPARAM,W.LPARAM,W.UINT,W.UINT,C.POINTER(C.c_size_t)],LRESULT),
    ('PostMessageW',[W.HWND,W.UINT,W.WPARAM,W.LPARAM],W.BOOL),
    ('DestroyWindow',[W.HWND],W.BOOL), ('GetWindowThreadProcessId',[W.HWND,C.POINTER(W.DWORD)],W.DWORD),
]:
    f=getattr(U,name);f.argtypes=args;f.restype=ret
K.GetModuleHandleW.argtypes=[W.LPCWSTR];K.GetModuleHandleW.restype=W.HINSTANCE
try:
    U.SetProcessDpiAwarenessContext(C.c_void_p(-4))
except (AttributeError, OSError):
    pass

def state(hwnd):
    r=W.RECT()
    if not U.GetWindowRect(hwnd,C.byref(r)):
        raise C.WinError(C.get_last_error())
    return {'rect':[r.left,r.top,r.right-r.left,r.bottom-r.top],
            'minimized':bool(U.IsIconic(hwnd)), 'maximized':bool(U.IsZoomed(hwnd)),
            'foreground':int(U.GetForegroundWindow() or 0)==hwnd}

def visible_rect(hwnd):
    rect=W.RECT()
    dwm=C.WinDLL('dwmapi')
    dwm.DwmGetWindowAttribute.argtypes=[W.HWND,W.DWORD,W.LPVOID,W.DWORD]
    hr=dwm.DwmGetWindowAttribute(hwnd,9,C.byref(rect),C.sizeof(rect))
    if hr:raise OSError('DwmGetWindowAttribute failed: '+str(hr))
    return [rect.left,rect.top,rect.right-rect.left,rect.bottom-rect.top]

def read_edit(hwnd):
    buf=C.create_unicode_buffer(2048);result=C.c_size_t()
    if not U.SendMessageTimeoutW(hwnd,0x000D,len(buf),C.cast(buf,C.c_void_p).value,2,2000,C.byref(result)):
        raise C.WinError(C.get_last_error())
    return buf.value

class Fixture:
    def __init__(self, tag):
        self.tag=tag;self.ready=threading.Event();self.handles={};self.error=None
        self.thread=threading.Thread(target=self.run,name='owned-win32-fixture',daemon=True)
        self.thread.start()
        if not self.ready.wait(8):raise RuntimeError('fixture creation timed out')
        if self.error:raise RuntimeError(self.error)
    def run(self):
        @PROC
        def proc(hwnd,msg,wp,lp):
            if msg==0x8001:
                foreground=U.GetForegroundWindow()
                foreground_thread=U.GetWindowThreadProcessId(foreground,None) if foreground else 0
                current_thread=K.GetCurrentThreadId()
                attached=False
                try:
                    if foreground_thread and foreground_thread!=current_thread:
                        attached=bool(U.AttachThreadInput(current_thread,foreground_thread,True))
                    return int(bool(U.SetForegroundWindow(hwnd)))
                finally:
                    if attached:U.AttachThreadInput(current_thread,foreground_thread,False)
            if msg==0x0010:
                U.DestroyWindow(hwnd);return 0
            if msg==0x0002:
                if hwnd==self.handles.get('target'):U.PostQuitMessage(0)
                return 0
            return U.DefWindowProcW(hwnd,msg,wp,lp)
        self.proc=proc
        try:
            inst=K.GetModuleHandleW(None);name='DVAcceptance'+self.tag
            wc=WC();wc.proc=proc;wc.instance=inst;wc.background=6;wc.name=name
            if not U.RegisterClassW(C.byref(wc)):raise C.WinError(C.get_last_error())
            for key,x in [('target',100),('control',780)]:
                hwnd=U.CreateWindowExW(0,name,'dv-gui-'+key+'-'+self.tag,0x10CF0000,x,120,600,340,None,None,inst,None)
                if not hwnd:raise C.WinError(C.get_last_error())
                self.handles[key]=int(hwnd)
            edit=U.CreateWindowExW(0,'EDIT','baseline',0x50810080,20,30,500,36,self.handles['target'],None,inst,None)
            if not edit:raise C.WinError(C.get_last_error())
            self.handles['edit']=int(edit)
            U.CreateWindowExW(0,'STATIC','Owned desktop-verbs acceptance fixture',0x50000000,20,90,500,30,self.handles['target'],None,inst,None)
            self.ready.set()
            msg=W.MSG()
            while U.GetMessageW(C.byref(msg),None,0,0)>0:
                U.TranslateMessage(C.byref(msg));U.DispatchMessageW(C.byref(msg))
        except Exception:
            self.error=traceback.format_exc();self.ready.set()
        finally:
            for key in ('control','target'):
                hwnd=self.handles.get(key)
                if hwnd and U.IsWindow(hwnd):U.DestroyWindow(hwnd)
    def close(self):
        for key in ('control','target'):
            hwnd=self.handles.get(key)
            if hwnd and U.IsWindow(hwnd):U.PostMessageW(hwnd,0x0010,0,0)
        self.thread.join(5)
        return not self.thread.is_alive() and all(not U.IsWindow(h) for h in self.handles.values())

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--output');ap.add_argument('--phase',choices=['inspect','all'],default='all');args=ap.parse_args()
    tag=uuid.uuid4().hex[:10]
    out=Path(args.output) if args.output else ROOT/'reports'/('gui-verbs-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+tag)
    out.mkdir(parents=True,exist_ok=False)
    report={'schema':'desktop-verbs.gui-acceptance.v1','timestamp':datetime.now().astimezone().isoformat(),
            'scope':'repository App.call + real configured providers; owned Win32 fixtures only; no production deployment',
            'completed':False,'cases':[],'assertions':{}}
    def save():
        (out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str)+'\n',encoding='utf-8')
    def case(name,fn):
        start=time.monotonic()
        try:
            checks,evidence=fn();entry={'name':name,'assertions':checks,'evidence':evidence,'passed':bool(checks) and all(checks.values())}
        except Exception:
            entry={'name':name,'passed':False,'error':traceback.format_exc()}
        entry['elapsed_s']=round(time.monotonic()-start,3);report['cases'].append(entry);save()
        print(json.dumps({'case':name,'passed':entry['passed'],'elapsed_s':entry['elapsed_s']},ensure_ascii=False),flush=True)
    fixture=None;original=int(U.GetForegroundWindow() or 0);timers=[]
    try:
        app=App.from_config(ROOT/'config.json');app.retry.max_attempts=1
        fixture=Fixture(tag);h=fixture.handles['target'];wid='w-'+str(h)
        report['fixture']={**fixture.handles,'window_id':wid,'pid':__import__('os').getpid()};save()
        def call(verb,**kw):return app.call(verb,provider='ad',**kw)
        def health():
            receipts={name:app.call('provider.health',provider=name) for name in app.providers}
            return {name:r.get('ok') is True for name,r in receipts.items()},receipts
        case('provider_health',health)
        snapshot=call('snapshot',window_id=wid,interactive_only=False,compact=False)
        report['snapshot']=snapshot
        if args.phase=='inspect':
            report['inspection']={'state':state(h),'edit_text':read_edit(fixture.handles['edit'])};save()
        else:
            def screenshot():
                path=out/'fixture.png';before=state(h);capture_rect=visible_rect(h)
                receipt=call('screenshot',window_id=wid,path=str(path))
                evidence={'receipt':receipt,'window':before,'dwm_visible_rect':capture_rect,'path':str(path),'exists':path.exists()}
                checks={'receipt_ok':receipt.get('ok') is True,'file_exists':path.is_file()}
                if path.exists():
                    with Image.open(path) as im:im.verify()
                    with Image.open(path) as im:
                        im.load();size=list(im.size);evidence.update(size=size,format=im.format,bytes=path.stat().st_size)
                        reported=(receipt.get('observed') or {}).get('data') or {}
                        checks.update(png=im.format=='PNG',nonempty=path.stat().st_size>0,
                                      dimensions_match_dwm=size==capture_rect[2:],
                                      dimensions_match_receipt=size==[reported.get('width'),reported.get('height')])
                return checks,evidence
            case('screenshot_file_readback',screenshot)
            def wait_transition():
                title='dv-ready-'+tag
                before_title='dv-gui-target-'+tag
                change={}
                def mutate():
                    change['at']=time.monotonic();change['ok']=bool(U.SetWindowTextW(h,title))
                timer=threading.Timer(2.0,mutate);timers.append(timer)
                start=time.monotonic();timer.start()
                receipt=call('wait',window=title,timeout_ms=6000);elapsed=time.monotonic()-start;timer.join(2)
                buf=C.create_unicode_buffer(256);U.GetWindowTextW(h,buf,256)
                return {'receipt_ok':receipt.get('ok') is True,'mutation_occurred':change.get('ok') is True,
                        'not_early':elapsed>=1.8,'bounded':elapsed<10,'native_title_matches':buf.value==title}, {'receipt':receipt,'elapsed_s':elapsed,'before_title':before_title,'after_title':buf.value,'mutation':change}
            case('wait_window_transition',wait_transition)
            def wait_timeout():
                start=time.monotonic();receipt=call('wait',window='dv-never-'+tag,timeout_ms=900);elapsed=time.monotonic()-start
                return {'receipt_failed':receipt.get('ok') is False,'timeout_code':(receipt.get('error') or {}).get('code')=='timeout','not_early':elapsed>=0.75,'bounded':elapsed<6}, {'receipt':receipt,'elapsed_s':elapsed}
            case('wait_window_timeout',wait_timeout)
            def window_action(verb,expected,**kw):
                before=state(h);receipt=call(verb,window_id=wid,**kw)
                deadline=time.monotonic()+2
                after=state(h)
                while not expected(after) and time.monotonic()<deadline:time.sleep(.05);after=state(h)
                return {'receipt_ok':receipt.get('ok') is True,'native_postcondition':bool(expected(after))},{'receipt':receipt,'before':before,'after':after}
            def focus_case():
                control=fixture.handles['control'];result=C.c_size_t()
                setup=bool(U.SendMessageTimeoutW(control,0x8001,0,0,2,2000,C.byref(result)))
                setup_foreground=int(U.GetForegroundWindow() or 0)
                checks,evidence=window_action('focus_window',lambda s:s['foreground'])
                checks['control_foreground_before_action']=setup and setup_foreground==control
                evidence['setup']={'send_ok':setup,'return_value':result.value,'foreground':setup_foreground,'control':control}
                return checks,evidence
            case('focus_window',focus_case)
            case('move_window',lambda:window_action('move_window',lambda s:s['rect'][:2]==[180,160],x=180,y=160))
            case('resize_window',lambda:window_action('resize_window',lambda s:s['rect'][2:]==[640,400],width=640,height=400))
            case('minimize',lambda:window_action('minimize',lambda s:s['minimized']))
            case('restore_from_minimize',lambda:window_action('restore',lambda s:not s['minimized'] and not s['maximized']))
            case('maximize',lambda:window_action('maximize',lambda s:s['maximized']))
            case('restore_from_maximize',lambda:window_action('restore',lambda s:not s['minimized'] and not s['maximized'] and s['rect']==[180,160,640,400]))
            refs=(snapshot.get('observed') or {}).get('refs') or []
            edit_refs=[r for r in refs if str(r.get('role','')).lower() in ('edit','textbox','textfield','text input','textinput')]
            report['edit_ref_candidates']=edit_refs;save()
            def batch(stop):
                if len(edit_refs)!=1:raise RuntimeError('Expected exactly one EDIT ref: '+repr(edit_refs))
                ref=edit_refs[0]['ref'];first='batch-first-'+tag;last='batch-last-'+tag
                U.SetWindowTextW(fixture.handles['edit'],'baseline')
                steps=[{'command':'set-value','args':{'ref':ref,'value':first}},
                       {'command':'set-value','args':{'ref_id':'@invalid:e999999','value':'must-fail'}},
                       {'command':'set-value','args':{'ref':ref,'value':last}}]
                receipt=call('batch',steps=steps,stop_on_error=stop,timeout_ms=10000)
                observed=read_edit(fixture.handles['edit']);data=(receipt.get('observed') or {}).get('data') or {}
                results=data.get('results') or []
                expected_count=2 if stop else 3
                checks={'native_value_matches':observed==(first if stop else last),'results_count':len(results)==expected_count,
                        'batch_envelope_ok':receipt.get('ok') is True,
                        'total_entries':data.get('total_entries')==3,
                        'completed_entries':data.get('completed_entries')==expected_count,
                        'not_started_entries':data.get('not_started_entries')==(1 if stop else 0),
                        'result_indices':[r.get('index') for r in results]==list(range(expected_count)),
                        'first_succeeded':bool(results and results[0].get('ok') is True),
                        'middle_failed':bool(len(results)>1 and results[1].get('ok') is False)}
                if stop:checks['stop_reason']=(data.get('stopped') or {})=={'index':1,'reason':'stop_on_error'}
                if not stop:checks['last_succeeded']=bool(len(results)>2 and results[2].get('ok') is True)
                return checks,{'receipt':receipt,'native_edit_text':observed,'stop_on_error':stop}
            case('batch_stop_on_error',lambda:batch(True))
            case('batch_continue_on_error',lambda:batch(False))
    except Exception:
        report['fatal_error']=traceback.format_exc()
    finally:
        for timer in timers:timer.cancel();timer.join(2)
        report['assertions']['owned_windows_cleaned']=fixture.close() if fixture else True
        if original and U.IsWindow(original):report['foreground_restore_requested']=bool(U.SetForegroundWindow(original))
        report['completed']=True
        report['assertions']['all_cases_passed']=bool(report['cases']) and all(c['passed'] for c in report['cases'])
        report['assertions']['no_fatal_error']='fatal_error' not in report
        report['ok']=all(report['assertions'].values());save()
        print(json.dumps({'report':str(out/'result.json'),'ok':report['ok'],'completed':True,'cases':len(report['cases']),'failed':[c['name'] for c in report['cases'] if not c['passed']],'cleanup':report['assertions']['owned_windows_cleaned']},ensure_ascii=False),flush=True)
    return 0 if report['ok'] else 1

if __name__=='__main__':raise SystemExit(main())

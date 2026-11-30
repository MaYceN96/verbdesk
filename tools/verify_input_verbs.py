"""Real input acceptance on owned Win32 windows; never touches user data."""
from __future__ import annotations
import argparse
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))
from verify_gui_verbs import U,K,PROC,WC,state,visible_rect
sys.path.insert(0,str(ROOT))
from dv.app import App
from dv.providers.ad import AgentDesktopProvider

U.SendMessageW.argtypes=[W.HWND,W.UINT,W.WPARAM,W.LPARAM];U.SendMessageW.restype=C.c_ssize_t
U.SetScrollRange.argtypes=[W.HWND,C.c_int,C.c_int,C.c_int,W.BOOL]
U.SetScrollPos.argtypes=[W.HWND,C.c_int,C.c_int,W.BOOL]
U.GetScrollPos.argtypes=[W.HWND,C.c_int];U.GetScrollPos.restype=C.c_int
U.GetCursorPos.argtypes=[C.POINTER(W.POINT)];U.SetCursorPos.argtypes=[C.c_int,C.c_int]
U.GetClientRect.argtypes=[W.HWND,C.POINTER(W.RECT)]
U.GetGUIThreadInfo.argtypes=[W.DWORD,W.LPVOID]

class GUIINFO(C.Structure):
    _fields_=[('cbSize',W.DWORD),('flags',W.DWORD),('hwndActive',W.HWND),('hwndFocus',W.HWND),('hwndCapture',W.HWND),('hwndMenuOwner',W.HWND),('hwndMoveSize',W.HWND),('hwndCaret',W.HWND),('rcCaret',W.RECT)]

def selection(hwnd):
    start=W.DWORD();end=W.DWORD()
    U.SendMessageW(hwnd,0xB0,C.addressof(start),C.addressof(end))
    return [start.value,end.value]

def wait_until(fn,seconds=2):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        if fn():return True
        time.sleep(.03)
    return bool(fn())

class InputFixture:
    def __init__(self,tag):
        self.tag=tag;self.handles={};self.ready=threading.Event();self.error=None
        self.thread=threading.Thread(target=self.run,daemon=True);self.thread.start()
        if not self.ready.wait(8):raise RuntimeError('fixture startup timeout')
        if self.error:raise RuntimeError(self.error)
    def run(self):
        @PROC
        def proc(hwnd,msg,wp,lp):
            if msg==0x8001:
                fg=U.GetForegroundWindow();ft=U.GetWindowThreadProcessId(fg,None) if fg else 0;ct=K.GetCurrentThreadId();attached=False
                try:
                    if ft and ft!=ct:attached=bool(U.AttachThreadInput(ct,ft,True))
                    return int(bool(U.SetForegroundWindow(hwnd)))
                finally:
                    if attached:U.AttachThreadInput(ct,ft,False)
            if msg in (0x114,0x115):
                axis=1 if msg==0x115 else 0;code=int(wp)&65535;pos=U.GetScrollPos(hwnd,axis)
                delta={0:-1,1:1,2:-10,3:10}.get(code,0)
                U.SetScrollPos(hwnd,axis,max(0,min(100,pos+delta)),True);return 0
            if msg==0x10:U.DestroyWindow(hwnd);return 0
            if msg==2:
                if hwnd==self.handles.get('target'):U.PostQuitMessage(0)
                return 0
            return U.DefWindowProcW(hwnd,msg,wp,lp)
        self.proc=proc
        try:
            inst=K.GetModuleHandleW(None);name='DVInput'+self.tag;wc=WC();wc.proc=proc;wc.instance=inst;wc.background=6;wc.name=name;wc.style=8
            if not U.RegisterClassW(C.byref(wc)):raise C.WinError(C.get_last_error())
            for key,x in [('target',140),('control',900)]:
                h=U.CreateWindowExW(0,name,'dv-input-'+key+'-'+self.tag,0x10FF0000,x,200,700,320,None,None,inst,None)
                if not h:raise C.WinError(C.get_last_error())
                self.handles[key]=int(h)
                for axis in (0,1):U.SetScrollRange(h,axis,0,100,True);U.SetScrollPos(h,axis,50,True)
            edit=U.CreateWindowExW(0,'EDIT','alpha beta gamma delta epsilon zeta',0x50810080,25,40,580,40,self.handles['target'],None,inst,None)
            if not edit:raise C.WinError(C.get_last_error())
            self.handles['edit']=int(edit)
            listing=U.CreateWindowExW(0,'LISTBOX','',0x50A00001,25,120,580,90,self.handles['target'],None,inst,None)
            if not listing:raise C.WinError(C.get_last_error())
            self.handles['listbox']=int(listing)
            for index in range(100):
                label=C.create_unicode_buffer('dv-row-%03d'%index)
                U.SendMessageW(listing,0x180,0,C.addressof(label))
            self.ready.set()
            msg=W.MSG()
            while U.GetMessageW(C.byref(msg),None,0,0)>0:U.TranslateMessage(C.byref(msg));U.DispatchMessageW(C.byref(msg))
        except Exception:self.error=traceback.format_exc();self.ready.set()
        finally:
            for key in ('control','target'):
                h=self.handles.get(key)
                if h and U.IsWindow(h):U.DestroyWindow(h)
    def foreground(self,key):
        value=C.c_size_t();h=self.handles[key]
        U.SendMessageTimeoutW(h,0x8001,0,0,2,2000,C.byref(value))
        return wait_until(lambda:int(U.GetForegroundWindow() or 0)==h)
    def close(self):
        for key in ('control','target'):
            h=self.handles.get(key)
            if h and U.IsWindow(h):U.PostMessageW(h,0x10,0,0)
        self.thread.join(5)
        return not self.thread.is_alive() and all(not U.IsWindow(h) for h in self.handles.values())

def main():
    tag=uuid.uuid4().hex[:10];out=ROOT/'reports'/('input-verbs-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+tag);out.mkdir()
    report={'schema':'desktop-verbs.input-acceptance.v1','completed':False,'scope':'repository App.call, owned native controls, not installed HTTP path','cases':[]}
    def save():(out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str)+'\n',encoding='utf-8')
    def case(name,fn):
        start=time.monotonic()
        try:
            checks,evidence=fn();row={'name':name,'assertions':checks,'evidence':evidence,'passed':bool(checks) and all(checks.values())}
        except Exception:row={'name':name,'passed':False,'error':traceback.format_exc()}
        row['elapsed_s']=round(time.monotonic()-start,3);report['cases'].append(row);save();print(json.dumps({k:row[k] for k in ('name','passed','elapsed_s')}),flush=True)
    fixture=None;original=int(U.GetForegroundWindow() or 0);cursor=W.POINT();U.GetCursorPos(C.byref(cursor))
    try:
        app=App.from_config(ROOT/'config.json');app.retry.max_attempts=1
        fixture=InputFixture(tag);h=fixture.handles['target'];control=fixture.handles['control'];edit=fixture.handles['edit'];wid='w-'+str(h)
        report['fixture']={**fixture.handles,'pid':os.getpid(),'window_id':wid};save()
        def call(verb,provider='ad',**kw):return app.call(verb,provider=provider,**kw)
        def health():
            receipts={n:call('provider.health',provider=n) for n in app.providers}
            return {n:r.get('ok') is True for n,r in receipts.items()},receipts
        case('provider_health',health)
        def invalid_wait():
            start=time.monotonic();r=call('wait',target='dv-absent-'+tag,timeout_ms=1500);elapsed=time.monotonic()-start
            return {'invalid_args':not r.get('ok') and r.get('error',{}).get('code')=='invalid_args','immediate':elapsed<.5},{'receipt':r,'elapsed_s':elapsed}
        case('wait_target_rejected',invalid_wait)
        def scroll(direction,amount,axis,expected):
            for x in (h,control):U.SetScrollPos(x,axis,50,True)
            fixture.foreground('control');fg=int(U.GetForegroundWindow() or 0)
            r=call('scroll',provider='cua',window_id=wid,pid=os.getpid(),direction=direction,amount=amount)
            wait_until(lambda:U.GetScrollPos(h,axis)==expected)
            actual=U.GetScrollPos(h,axis);other=U.GetScrollPos(control,axis)
            return {'receipt_ok':r.get('ok') is True,'target_position':actual==expected,'other_window_unchanged':other==50,'foreground_unchanged':int(U.GetForegroundWindow() or 0)==fg},{'receipt':r,'axis':axis,'before':50,'after':actual,'expected':expected,'control':other,'foreground_before':fg,'foreground_after':int(U.GetForegroundWindow() or 0)}
        for direction,amount,axis,expected in [('down',3,1,53),('up',2,1,48),('right',4,0,54),('left',1,0,49)]:
            case('scroll_'+direction,lambda d=direction,a=amount,x=axis,e=expected:scroll(d,a,x,e))
        def scroll_to():
            listing=fixture.handles['listbox'];U.SendMessageW(listing,0x197,0,0)
            before=int(U.SendMessageW(listing,0x18E,0,0))
            snap=call('snapshot',window_id=wid,interactive_only=False,compact=False,max_depth=20)
            candidates=[r for r in snap.get('observed',{}).get('refs',[]) if r.get('name')=='dv-row-080']
            if len(candidates)!=1:raise RuntimeError('Expected offscreen row ref: '+json.dumps(snap,ensure_ascii=False))
            r=call('scroll_to',ref=candidates[0]['ref'],window_id=wid)
            wait_until(lambda:int(U.SendMessageW(listing,0x18E,0,0))>before)
            after=int(U.SendMessageW(listing,0x18E,0,0));rect=W.RECT()
            U.SendMessageW(listing,0x198,80,C.addressof(rect))
            client=W.RECT();U.GetClientRect(listing,C.byref(client))
            visible=rect.top>=0 and rect.bottom<=client.bottom
            return {'receipt_ok':r.get('ok') is True,'initially_offscreen':before==0,'top_index_changed':after>before,'native_item_visible':visible}, {'receipt':r,'top_index_before':before,'top_index_after':after,'item_rect':[rect.left,rect.top,rect.right,rect.bottom],'client_height':client.bottom}
        case('scroll_to_offscreen_list_item',scroll_to)
        def snap_ref(provider):
            r=call('snapshot',provider=provider,window_id=wid,pid=os.getpid(),interactive_only=False,compact=False)
            refs=r.get('observed',{}).get('refs',[])
            candidates=[x for x in refs if x.get('role') in ('textfield','edit','textbox','Edit')]
            if len(candidates)!=1:raise RuntimeError('Expected single edit ref: '+json.dumps(r,ensure_ascii=False))
            return candidates[0]['ref'],r
        def dbl(provider):
            U.SendMessageW(edit,0xB1,0,0)
            fixture.foreground('control' if provider=='cua' else 'target')
            ref,snap=snap_ref(provider)
            r=call('double_click',provider=provider,ref=ref,window_id=wid,pid=os.getpid())
            wait_until(lambda:selection(edit)[1]>selection(edit)[0]);sel=selection(edit)
            return {'receipt_ok':r.get('ok') is True,'native_word_selection':sel[1]>sel[0]}, {'receipt':r,'selection':sel,'ref':ref}
        case('double_click_cua',lambda:dbl('cua'))
        # Explicit, test-local permission to use the AD foreground path.
        ad=app.providers['ad']
        if not isinstance(ad,AgentDesktopProvider):raise RuntimeError('Expected AD provider')
        ad.headed=True
        case('double_click_ad_headed',lambda:dbl('ad'))
        def hover():
            fixture.foreground('target');U.SetCursorPos(20,20);ref,_=snap_ref('ad')
            r=call('hover',ref=ref,window_id=wid);point=W.POINT();U.GetCursorPos(C.byref(point));rect=state(edit)['rect']
            inside=rect[0]<=point.x<rect[0]+rect[2] and rect[1]<=point.y<rect[1]+rect[3]
            return {'receipt_ok':r.get('ok') is True,'native_cursor_inside_target':inside},{'receipt':r,'cursor':[point.x,point.y],'target_rect':rect}
        case('hover_ad_headed',hover)
        def right(provider):
            fixture.foreground('target');ref,_=snap_ref(provider)
            r=call('right_click',provider=provider,ref=ref,window_id=wid,pid=os.getpid())
            info=GUIINFO();info.cbSize=C.sizeof(info);thread_id=U.GetWindowThreadProcessId(h,None)
            def menu_present():return bool(U.GetGUIThreadInfo(thread_id,C.byref(info)) and info.hwndMenuOwner)
            visible=wait_until(menu_present);owner=int(info.hwndMenuOwner or 0)
            U.PostMessageW(edit,0x1F,0,0);U.PostMessageW(h,0x1F,0,0)
            return {'receipt_ok':r.get('ok') is True,'native_menu_owner':visible and owner in (h,edit)}, {'receipt':r,'menu_owner':owner,'target':h,'edit':edit}
        case('right_click_cua',lambda:right('cua'))
        case('right_click_ad_headed',lambda:right('ad'))
        def drag():
            fixture.foreground('target');U.SendMessageW(edit,0xB1,0,0);rect=state(edit)['rect'];x,y=rect[:2]
            r=call('drag',from_x=x+6,from_y=y+18,to_x=x+125,to_y=y+18,duration=400,drop_delay=100)
            wait_until(lambda:selection(edit)[1]-selection(edit)[0]>3);sel=selection(edit)
            return {'receipt_ok':r.get('ok') is True,'native_text_selection':sel[1]-sel[0]>3},{'receipt':r,'selection':sel,'edit_rect':rect}
        case('drag_ad_headed',drag)
    except Exception:report['fatal_error']=traceback.format_exc()
    finally:
        report['cleanup_verified']=fixture.close() if fixture else True
        if original and U.IsWindow(original):U.SetForegroundWindow(original)
        U.SetCursorPos(cursor.x,cursor.y)
        report['completed']=True;report['ok']=bool(report['cases']) and all(c['passed'] for c in report['cases']) and report['cleanup_verified'] and 'fatal_error' not in report;save()
        print(json.dumps({'report':str(out/'result.json'),'ok':report['ok'],'cases':len(report['cases']),'failed':[c['name'] for c in report['cases'] if not c['passed']],'cleanup':report['cleanup_verified']}),flush=True)
    return 0 if report['ok'] else 1
if __name__=='__main__':raise SystemExit(main())

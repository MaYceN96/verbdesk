"""Two real child LISTBOX surfaces, independent top-index readback."""
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dv.app import App
from dv.providers.cua import CuaDriverProvider
from verify_cua_recovery import Daemon
from verify_input_verbs import InputFixture,U,wait_until
from verify_gui_verbs import state,visible_rect


def main():
    tag=uuid.uuid4().hex[:8];out=ROOT/'reports'/('nested-scroll-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+tag);out.mkdir()
    report={'completed':False,'cases':[],'scope':'isolated daemon and owned two native child LISTBOX surfaces'}
    daemon=Daemon(out,tag);fixture=None
    original=int(U.GetForegroundWindow() or 0);cursor=W.POINT();U.GetCursorPos(C.byref(cursor))
    def save():(out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    try:
        daemon.start();fixture=InputFixture(tag);h=fixture.handles['target'];left=fixture.handles['listbox']
        # Create the second LISTBOX on the fixture GUI thread via a message.
        right_holder={}
        import threading
        # Existing HWND operations can be sent cross-thread; child creation must run in owner callback.
        from verify_gui_verbs import PROC
        oldproc=fixture.proc
        @PROC
        def proc(hwnd,msg,wp,lp):
            if msg==0x8002:
                inst=C.windll.kernel32.GetModuleHandleW(None)
                right=U.CreateWindowExW(0,'LISTBOX','',0x50A00001,335,120,260,90,h,None,inst,None)
                right_holder['hwnd']=int(right or 0)
                if right:
                    for i in range(100):
                        label=C.create_unicode_buffer('right-row-%03d'%i);U.SendMessageW(right,0x180,0,C.addressof(label))
                return int(bool(right))
            return oldproc(hwnd,msg,wp,lp)
        setter=U.SetWindowLongPtrW;setter.argtypes=[W.HWND,C.c_int,C.c_void_p];setter.restype=C.c_ssize_t
        setter(h,-4,C.cast(proc,C.c_void_p));U.SendMessageW(h,0x8002,0,0)
        right=right_holder['hwnd'];fixture.handles['right_listbox']=right
        U.MoveWindow.argtypes=[W.HWND,C.c_int,C.c_int,C.c_int,C.c_int,W.BOOL]
        U.MoveWindow(left,25,120,260,90,True)
        if not right:raise RuntimeError('second listbox creation failed')
        app=App(providers={'cua':CuaDriverProvider(str(daemon.exe),socket=daemon.socket)},order=['cua']);app.retry.max_attempts=1
        def top(hwnd):return int(U.SendMessageW(hwnd,0x18E,0,0))
        provider=app.providers['cua']
        def prime_screenshot():
            payload={'window_id':int(h),'pid':os.getpid(),'session':provider.session,'include_screenshot':True,'tree_format':'elements'}
            env=provider.run_json(provider._argv('get_window_state',payload),timeout_s=25)
            return {k:v for k,v in env.items() if k not in ('screenshot_png_b64','image_b64','screenshot')}
        def call(target,foreground=False):
            r=state(target)['rect'];vr=visible_rect(h)
            x=r[0]+r[2]/2-vr[0];y=r[1]+r[3]/2-vr[1]
            return app.call('scroll',provider='cua',pid=os.getpid(),window_id='w-'+str(h),x=x,y=y,direction='down',amount=3,foreground=foreground)
        for target in (left,right):U.SendMessageW(target,0x197,0,0)
        background=call(left)
        time.sleep(.2)
        report['background']={'receipt':background,'left':top(left),'right':top(right)}
        for name,target,other in [('left',left,right),('right',right,left)]:
            before={name:top(target),'other':top(other)};fixture.foreground('target');prime=prime_screenshot()
            r=call(target,True);wait_until(lambda:top(target)>before[name]);after={name:top(target),'other':top(other)}
            checks={'receipt_ok':r.get('ok') is True,'target_scrolled':after[name]>before[name],'other_unchanged':after['other']==before['other']}
            report['cases'].append({'name':name,'assertions':checks,'passed':all(checks.values()),'before':before,'after':after,'prime':prime,'receipt':r});save()
    except Exception:
        import traceback
        report['error']=traceback.format_exc()
    finally:
        report['fixture_cleanup']=fixture.close() if fixture else True;report['daemon_cleanup']=daemon.close()
        if original and U.IsWindow(original):U.SetForegroundWindow(original)
        U.SetCursorPos(cursor.x,cursor.y);report['completed']=True
        report['ok']=len(report['cases'])==2 and all(c['passed'] for c in report['cases']) and report['fixture_cleanup'] and report['daemon_cleanup'];save();print(json.dumps(report,ensure_ascii=False,indent=2));print(str(out/'result.json'))
    return 0 if report['ok'] else 1

if __name__=='__main__':raise SystemExit(main())

"""Fault recovery acceptance on an isolated CUA daemon and owned fixtures.

No production daemon is stopped. Lost-reply injection is applied only after a
real action returns; native scroll state proves whether a replay happened.
"""
from __future__ import annotations
import argparse
import ctypes as C
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback
import uuid
from typing import cast
import psutil

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dv.app import App
from dv.providers.cua import CuaDriverProvider
from dv.providers.base import CliError
from verify_input_verbs import InputFixture,U,wait_until
from verify_gui_verbs import read_edit

class Daemon:
    def __init__(self,out,tag):
        self.out=out;self.exe=ROOT/'vendor/bin/cua/cua-driver.exe';self.socket='\\\\.\\pipe\\dv-recovery-'+tag
        self.proc=None;self.runs=[];self.logs=[]
    def raw(self,tool,payload):
        r=subprocess.run([str(self.exe),'call',tool,json.dumps(payload),'--socket',self.socket],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=25,creationflags=0x08000000)
        try:env=json.loads(r.stdout)
        except ValueError:env={'stdout':r.stdout,'stderr':r.stderr}
        return {'exit_code':r.returncode,'response':env,'stderr':r.stderr}
    def start(self):
        log=open(self.out/('daemon-%d.log'%len(self.runs)),'wb');self.logs.append(log)
        self.proc=subprocess.Popen([str(self.exe),'serve','--socket',self.socket,'--pid-file',str(self.out/'daemon.pid'),'--permission-mode','standard','--no-overlay'],stdout=log,stderr=log,creationflags=0x08000000)
        self.runs.append({'pid':self.proc.pid,'started':datetime.now().astimezone().isoformat()})
        for _ in range(20):
            if self.proc.poll() is not None:raise RuntimeError('isolated daemon exited: '+str(self.proc.returncode))
            r=self.raw('health_report',{})
            if r['exit_code']==0:return r
            time.sleep(.2)
        raise RuntimeError('isolated daemon not ready')
    def stop(self):
        if self.proc is None:return True
        children=psutil.Process(self.proc.pid).children(recursive=True) if self.proc.poll() is None else []
        if self.proc.poll() is None:self.proc.terminate()
        self.proc.wait(timeout=10)
        for child in children:
            try:child.terminate()
            except psutil.NoSuchProcess:pass
        _,alive=psutil.wait_procs(children,timeout=5)
        for child in alive:child.kill()
        self.runs[-1]['exit_code']=self.proc.returncode
        self.proc=None
        return not alive
    def close(self):
        ok=self.stop()
        for f in self.logs:f.close()
        return ok

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--group',choices=['all','lifecycle','lost'],default='all');args=ap.parse_args()
    tag=uuid.uuid4().hex[:8];out=ROOT/'reports'/('cua-recovery-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+tag);out.mkdir()
    production_before=[(p.pid,p.create_time()) for p in psutil.process_iter(['name']) if p.info['name'] and p.info['name'].lower()=='cua-driver.exe']
    report={'schema':'desktop-verbs.cua-recovery.v1','completed':False,'cases':[],'scope':'isolated standard/no-overlay daemon; native owned fixtures; lost-reply fault injection after real scroll effect'}
    daemon=Daemon(out,tag);fixtures=[];trace=[]
    def save():(out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
    def case(name,fn):
        t=time.monotonic()
        try:
            checks,evidence=fn();r={'name':name,'assertions':checks,'evidence':evidence,'passed':bool(checks) and all(checks.values())}
        except Exception:r={'name':name,'passed':False,'error':traceback.format_exc()}
        r['elapsed_s']=round(time.monotonic()-t,3);report['cases'].append(r);save();print(json.dumps({'case':name,'passed':r['passed'],'elapsed_s':r['elapsed_s']}),flush=True)
    try:
        report['daemon_health']=daemon.start();report['socket']=daemon.socket
        for n in ('a','b'):fixtures.append(InputFixture(tag+n))
        provider=CuaDriverProvider(str(daemon.exe),socket=daemon.socket,timeout_s=20,session='recovery-'+tag)
        app=App(providers={'cua':provider},order=['cua'])
        children={name:app.for_caller(name) for name in ('a','b')};providers={name:cast(CuaDriverProvider,children[name].providers['cua']) for name in children}
        raw_methods={}
        for name,p in providers.items():
            original=p.run_json;raw_methods[name]=original
            def traced(argv,timeout_s=None,original=original,name=name):
                payload=json.loads(argv[2]) if len(argv)>2 and argv[2].startswith('{') else {}
                row={'caller':name,'tool':argv[1],'payload':payload};trace.append(row)
                try:
                    env=original(argv,timeout_s);row['response']=env;return env
                except Exception as e:row['exception']=str(e);raise
            p.run_json=traced
        def call(name,verb,**kw):
            f=fixtures[0 if name=='a' else 1]
            return app.call(verb,caller=name,provider='cua',window_id='w-'+str(f.handles['target']),pid=os.getpid(),**kw)
        def snap(name):return call(name,'snapshot',max_elements=250)
        def edit_ref(receipt):return next(x for x in receipt.get('observed',{}).get('refs',[]) if x.get('role') in ('textfield','edit','textbox','Edit','TextBox'))['ref']
        def session_of(name):return next(x['payload']['session'] for x in reversed(trace) if x['caller']==name and x['tool']=='get_window_state')
        initial={name:snap(name) for name in children};refs={name:edit_ref(r) for name,r in initial.items()}
        case('baseline_two_callers',lambda:({'a_ok':initial['a'].get('ok') is True,'b_ok':initial['b'].get('ok') is True,'sessions_distinct':session_of('a')!=session_of('b')},{'receipts':initial,'sessions':{n:session_of(n) for n in children}}))
        if args.group in ('all','lifecycle'):
            def partial_recovery():
                old_entry=next(x for x in initial['a']['observed']['refs'] if x['ref']==refs['a'])
                ended=daemon.raw('end_session',{'session':session_of('a')})
                partial=call('a','query',query='dv-row-080',max_elements=250)
                before=read_edit(fixtures[0].handles['edit']);n=len(trace)
                rejected=call('a','set_value',ref=old_entry['ref'],ref_version=old_entry['ref_version'],value='partial-old-must-not-land')
                return {'query_recovered':partial.get('ok') is True,'nonempty_partial':bool(partial.get('observed',{}).get('refs')),'edit_not_in_partial':all(x['ref']!=old_entry['ref'] for x in partial.get('observed',{}).get('refs',[])),'old_version_rejected':rejected.get('error',{}).get('code')=='stale_ref','no_write_dispatched':not any(x['tool']=='set_value' for x in trace[n:]),'native_unchanged':read_edit(fixtures[0].handles['edit'])==before},{'end':ended,'partial':partial,'rejected':rejected}
            case('partial_snapshot_drops_previous_generation',partial_recovery)
            fresh_a=snap('a');refs['a']=edit_ref(fresh_a)
            def end_recover():
                old=session_of('a');ended=daemon.raw('end_session',{'session':old});n=len(trace);r=snap('a')
                return {'ended':ended['exit_code']==0,'read_recovered':r.get('ok') is True},{'ended_session':old,'end_response':ended,'receipt':r,'trace':trace[n:]}
            case('ended_session_read_recovers',end_recover)
            def unaffected():
                r=call('b','set_value',ref=refs['b'],value='caller-b-alive')
                return {'b_action_ok':r.get('ok') is True,'native_b':read_edit(fixtures[1].handles['edit'])=='caller-b-alive','native_a_unchanged':read_edit(fixtures[0].handles['edit'])=='alpha beta gamma delta epsilon zeta'},{'receipt':r}
            case('other_caller_after_end',unaffected)
            def old_end_ref():
                before=read_edit(fixtures[0].handles['edit']);r=call('a','set_value',ref=refs['a'],value='old-end-ref-must-not-land')
                return {'old_ref_rejected':r.get('ok') is False,'no_effect':read_edit(fixtures[0].handles['edit'])==before},{'receipt':r,'after':read_edit(fixtures[0].handles['edit'])}
            case('old_ref_after_end',old_end_ref)
            fresh=snap('a');old=edit_ref(fresh)
            old_version=next(x['ref_version'] for x in fresh['observed']['refs'] if x['ref']==old)
            b_before_restart=snap('b');b_old=edit_ref(b_before_restart)
            b_old_version=next(x['ref_version'] for x in b_before_restart['observed']['refs'] if x['ref']==b_old)
            before_b=read_edit(fixtures[1].handles['edit'])
            stopped=daemon.stop();daemon.start();report['restart_old_daemon_stopped']=stopped
            def old_restart_ref():
                before=read_edit(fixtures[0].handles['edit']);n=len(trace);r=call('a','set_value',ref=old,ref_version=old_version,value='restart-old-must-not-land')
                return {'old_ref_rejected':r.get('ok') is False,'target_unchanged':read_edit(fixtures[0].handles['edit'])==before,'b_unchanged':read_edit(fixtures[1].handles['edit'])==before_b},{'receipt':r,'trace':trace[n:]}
            case('old_ref_after_restart',old_restart_ref)
            def b_old_restart_ref():
                n=len(trace);r=call('b','set_value',ref=b_old,ref_version=b_old_version,value='b-old-must-not-land')
                return {'old_ref_rejected':r.get('ok') is False,'native_b_unchanged':read_edit(fixtures[1].handles['edit'])==before_b,'no_set_value_dispatched':not any(x['tool']=='set_value' for x in trace[n:])},{'receipt':r,'trace':trace[n:]}
            case('previously_unaffected_caller_old_ref_after_restart',b_old_restart_ref)
            def old_get_after_restart():
                n=len(trace);r=call('a','get',ref=old,ref_version=old_version,property='value')
                return {'old_get_rejected':r.get('ok') is False,'no_snapshot_dispatched':not any(x['tool']=='get_window_state' for x in trace[n:])},{'receipt':r}
            case('old_get_after_restart',old_get_after_restart)
            def restart_reads():
                a_after=snap('a');b=snap('b')
                return {'a_recovered':a_after.get('ok') is True,'b_recovered':b.get('ok') is True},{'a':a_after,'b':b}
            case('restart_reads_recover',restart_reads)
            def fresh_action():
                r=snap('a');entry=next(x for x in r['observed']['refs'] if x['ref']==edit_ref(r))
                written=call('a','set_value',ref=entry['ref'],ref_version=entry['ref_version'],value='fresh-after-recovery')
                return {'fresh_snapshot_ok':r.get('ok') is True,'fresh_action_ok':written.get('ok') is True,'native_effect':read_edit(fixtures[0].handles['edit'])=='fresh-after-recovery'}, {'snapshot':r,'receipt':written}
            case('fresh_versioned_ref_after_recovery',fresh_action)
            def queue_after_fault():
                results={}
                def run(name):results[name]=call(name,'scroll',direction='down',amount=1)
                threads=[threading.Thread(target=run,args=(n,)) for n in children]
                for t in threads:t.start()
                for t in threads:t.join(30)
                return {'threads_finished':all(not t.is_alive() for t in threads),'both_callers_ok':len(results)==2 and all(x.get('ok') for x in results.values())},results
            case('queue_progress_after_restart',queue_after_fault)
        if args.group in ('all','lost'):
            for fault in ('timeout','session has ended'):
                def lost_reply(fault=fault):
                    p=providers['a'];normal=p.run_json;calls=[];h=fixtures[0].handles['target'];U.SetScrollPos(h,1,50,True)
                    def inject(argv,timeout_s=None):
                        env=normal(argv,timeout_s)
                        if argv[1]=='scroll':
                            calls.append(env)
                            if len(calls)==1:raise CliError('injected lost response after delivery: '+fault)
                        return env
                    p.run_json=inject
                    try:r=call('a','scroll',direction='down',amount=1)
                    finally:p.run_json=normal
                    wait_until(lambda:U.GetScrollPos(h,1)>50);pos=U.GetScrollPos(h,1)
                    return {'no_automatic_replay':len(calls)==1,'exactly_one_native_effect':pos==51,'receipt_failed':r.get('ok') is False},{'fault':fault,'receipt':r,'upstream_dispatches':len(calls),'native_scroll_before':50,'native_scroll_after':pos}
                case('lost_reply_'+fault.replace(' ','_'),lost_reply)
    except Exception:report['fatal_error']=traceback.format_exc()
    finally:
        report['fixture_cleanup']=all([f.close() for f in fixtures]);report['daemon_cleanup']=daemon.close();report['daemon_runs']=daemon.runs
        report['production_daemons_untouched']=all(psutil.pid_exists(pid) and psutil.Process(pid).create_time()==created for pid,created in production_before)
        report['trace']=trace;report['completed']=True
        report['ok']=bool(report['cases']) and all(c['passed'] for c in report['cases']) and report['fixture_cleanup'] and report['daemon_cleanup'] and report['production_daemons_untouched'] and 'fatal_error' not in report;save()
        print(json.dumps({'report':str(out/'result.json'),'ok':report['ok'],'cases':len(report['cases']),'failed':[c['name'] for c in report['cases'] if not c['passed']],'cleanup':report['fixture_cleanup'] and report['daemon_cleanup']}),flush=True)
    return 0 if report['ok'] else 1
if __name__=='__main__':raise SystemExit(main())

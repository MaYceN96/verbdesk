"""Authenticated production acceptance. Keys stay in memory and never enter reports."""
import argparse
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import time
import traceback
import urllib.request
import urllib.error
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'));sys.path.insert(0,str(ROOT))
from dv.client import load_config
from verify_input_verbs import InputFixture,U,selection,wait_until
from verify_gui_verbs import state,read_edit
from PIL import Image
OUT=ROOT/'reports/production-baseline-20261118-233212'


def main():
    global OUT
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path)
    options = parser.parse_args()
    if options.output:
        OUT = options.output.resolve()
        OUT.mkdir(parents=True, exist_ok=False)
    cfg=load_config();key_a=cfg['api_key']
    key_b_file=os.environ.get('DV_KEY_B_FILE')
    if not key_b_file: raise SystemExit('set DV_KEY_B_FILE to a JSON file holding a second caller key: {"key": "..."}')
    key_b=json.loads(Path(key_b_file).read_text(encoding='utf-8-sig'))['key']
    op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    report={'completed':False,'scope':'production protected HTTP 56202 plus live relay MCP 56201; owned Win32 controls','cases':[]}
    def save():(OUT/'live.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
    def request(path,body=None,key=key_a):
        req=urllib.request.Request('http://127.0.0.1:56202'+path,data=json.dumps(body).encode() if body is not None else None,headers={'X-API-Key':key,'Content-Type':'application/json'})
        try:
            with op.open(req,timeout=35) as f:return f.status,json.load(f)
        except urllib.error.HTTPError as e:return e.code,json.load(e)
    def call(verb,key=key_a,**args):return request('/call',{'verb':verb,'args':args},key)[1]
    def case(name,fn):
        try:
            checks,evidence=fn();row={'name':name,'assertions':checks,'evidence':evidence,'passed':bool(checks) and all(checks.values())}
        except Exception:row={'name':name,'passed':False,'error':traceback.format_exc()}
        report['cases'].append(row);save();print(json.dumps({'case':name,'passed':row['passed']}),flush=True)
    fixture=None;original=int(U.GetForegroundWindow() or 0)
    try:
        tag=uuid.uuid4().hex[:8];fixture=InputFixture(tag);h=fixture.handles['target'];edit=fixture.handles['edit'];wid='w-'+str(h)
        report['fixture']={**fixture.handles,'pid':os.getpid()};save()
        def health():
            status,data=request('/health');report['health']=data
            return {'http_200':status==200,'ad':data.get('providers',{}).get('ad',{}).get('ok') is True,'cua':data.get('providers',{}).get('cua',{}).get('ok') is True,'broker':data.get('elevation',{}).get('ok') is True},data
        case('production_health',health)
        def authentication():
            missing,_=request('/verbs',key='');bad,_=request('/verbs',key='invalid-baseline-key')
            _,a=request('/identity');_,b=request('/identity',key=key_b)
            return {'missing_401':missing==401,'invalid_401':bad==401,'distinct_callers':a.get('caller')!=b.get('caller'),'both_authenticated':a.get('authenticated') and b.get('authenticated')},{'a':a,'b':b,'missing_status':missing,'invalid_status':bad}
        case('authentication',authentication)
        def wait_contract():
            r=call('wait',target='absent-'+tag,timeout_ms=500,provider='ad')
            return {'invalid_args':not r.get('ok') and r.get('error',{}).get('code')=='invalid_args'},{'receipt':r}
        case('wait_target_rejected',wait_contract)
        def provider_boundary():
            r=call('collapse',provider='cua')
            return {'unsupported':not r.get('ok') and r.get('error',{}).get('code')=='unsupported_action'},{'receipt':r}
        case('forced_provider_registry_boundary',provider_boundary)
        snap=call('snapshot',provider='ad',window_id=wid,interactive_only=False)
        refs=snap.get('observed',{}).get('refs',[]);ref=next(x for x in refs if x.get('role')=='textfield')
        report['snapshot']=snap;save()
        def write_read():
            text='production-'+tag;r=call('set_value',provider='ad',ref=ref['ref'],ref_version=ref['ref_version'],value=text,window_id=wid)
            return {'receipt_ok':r.get('ok') is True,'native_value':read_edit(edit)==text},{'receipt':r,'native_text':read_edit(edit)}
        case('write_and_native_readback',write_read)
        def isolation():
            before=read_edit(edit)
            r=call('set_value',key=key_b,provider='ad',ref=ref['ref'],value='foreign-must-not-land',window_id=wid)
            return {'foreign_ref_denied':not r.get('ok') and r.get('error',{}).get('code') in ('stale_ref','denied'),'native_unchanged':read_edit(edit)==before},{'receipt':r,'before':before,'after':read_edit(edit)}
        case('caller_ref_isolation',isolation)
        def stale_version():
            r=call('set_value',provider='ad',ref=ref['ref'],ref_version=ref['ref_version']+123,value='stale-must-not-land',window_id=wid)
            return {'stale_ref':not r.get('ok') and r.get('error',{}).get('code')=='stale_ref','not_written':read_edit(edit)!='stale-must-not-land'},{'receipt':r}
        case('stale_version_rejected',stale_version)
        def screenshot():
            path=OUT/'production-fixture.png';r=call('screenshot',provider='ad',window_id=wid,path=str(path))
            with Image.open(path) as im:im.load();size=list(im.size)
            data=r.get('observed',{}).get('data',{})
            return {'receipt_ok':r.get('ok') is True,'decoded_dimensions':size==[data.get('width'),data.get('height')]},{'receipt':r,'image_size':size}
        case('screenshot',screenshot)
        def scroll():
            U.SetScrollPos(h,1,50,True);U.SetScrollPos(fixture.handles['control'],1,50,True)
            scope=dict(provider='cua',window_id=wid,pid=os.getpid())
            ready=call('snapshot',**scope)
            if not ready.get('ok'):return {'session_read_ready':False},{'receipt':ready}
            r=call('scroll',**scope,direction='down',amount=3)
            wait_until(lambda:U.GetScrollPos(h,1)==53)
            return {'receipt_ok':r.get('ok') is True,'target_moved':U.GetScrollPos(h,1)==53,'control_unchanged':U.GetScrollPos(fixture.handles['control'],1)==50},{'receipt':r,'target':U.GetScrollPos(h,1)}
        case('scroll_native_readback',scroll)
        def cua_recovery():
            from dv.app import App
            from dv.providers.cua import CuaDriverProvider
            driver=App.from_config(ROOT/'config.json').providers['cua']
            assert isinstance(driver,CuaDriverProvider)
            _,identity=request('/identity')
            session='recovery-acceptance-'+tag
            effective='dv-'+hashlib.sha256(identity['caller'].encode()).hexdigest()[:24]+'-'+hashlib.sha256(session.encode()).hexdigest()[:16]
            scope=dict(provider='cua',window_id=wid,pid=os.getpid(),session=session)
            def edit_ref(r):
                return next(x for x in r['observed']['refs'] if x['role'].lower() in ('edit','textfield','textbox'))
            def write(entry,value,key=key_a):
                return call('set_value',key=key,**scope,ref=entry['ref'],ref_version=entry['ref_version'],value=value)
            try:
                old=edit_ref(call('snapshot',**scope))
                ended=driver.run_json(driver._argv('end_session',{'session':effective}),timeout_s=15)
                partial=call('query',**scope,query='dv-row-080',max_elements=250)
                before=read_edit(edit)
                rejected=write(old,'old-must-not-land')
                old_unchanged=read_edit(edit)==before
                fresh=edit_ref(call('snapshot',**scope))
                foreign=write(fresh,'foreign-must-not-land',key_b)
                foreign_unchanged=read_edit(edit)==before
                written=write(fresh,'cua-recovered-'+tag)
                refs=partial.get('observed',{}).get('refs',[])
                return {'session_ended':ended.get('active') is False,'partial_recovered':partial.get('ok') is True and bool(refs) and all(x['ref']!=old['ref'] for x in refs),'old_rejected':rejected.get('error',{}).get('code')=='stale_ref' and old_unchanged,'foreign_rejected':foreign.get('error',{}).get('code')=='stale_ref' and foreign_unchanged,'fresh_written':written.get('ok') is True and read_edit(edit)=='cua-recovered-'+tag},{'ended':ended,'partial':partial,'rejected':rejected,'foreign':foreign,'written':written}
            finally:
                driver.run_json(driver._argv('end_session',{'session':effective}),timeout_s=15)
        case('cua_recovery_over_http',cua_recovery)
        def geometry():
            r=call('move_window',provider='ad',window_id=wid,x=210,y=190)
            return {'receipt_ok':r.get('ok') is True,'native_position':state(h)['rect'][:2]==[210,190]},{'receipt':r,'native':state(h)}
        case('window_geometry',geometry)
        def batch():
            r=call('batch',provider='ad',steps=[{'command':'set-value','args':{'ref':ref['ref'],'value':'batch-first-'+tag}},{'command':'set-value','args':{'ref_id':'@invalid:e9999','value':'fail'}},{'command':'set-value','args':{'ref':ref['ref'],'value':'must-not-run'}}],stop_on_error=True)
            data=r.get('observed',{}).get('data',{})
            return {'outer_ok':r.get('ok') is True,'stopped_at_middle':data.get('stopped')=={'index':1,'reason':'stop_on_error'},'first_effect_retained':read_edit(edit)=='batch-first-'+tag,'last_not_started':data.get('not_started_entries')==1},{'receipt':r,'native_text':read_edit(edit)}
        case('batch_failure_stop',batch)
        def scope_denial():
            s,r=request('/call',{'verb':'shell_run','args':{'command':'echo forbidden'}},key_b)
            return {'scope_denied':s==403 or (not r.get('ok') and r.get('error',{}).get('code')=='denied')},{'http_status':s,'receipt':r}
        case('gui_only_shell_denied',scope_denial)
        def shell_medium():
            r=call('shell_run',command='C:\\Windows\\System32\\whoami.exe /groups',timeout_s=5)
            text=r.get('stdout','')
            return {'exit_zero':r.get('exit_code')==0,'medium':'S-1-16-8192' in text,'not_high':'S-1-16-12288' not in text},{'receipt':r}
        case('ordinary_shell_medium',shell_medium)
        def mcp():
            sock=socket.create_connection(('127.0.0.1',56201),timeout=15);sock.settimeout(35);stream=sock.makefile('rwb',buffering=0)
            results={}
            try:
                stream.write(('DV-RELAY 1 key='+key_a+'\n').encode())
                def rpc(id,method,params):
                    stream.write((json.dumps({'jsonrpc':'2.0','id':id,'method':method,'params':params})+'\n').encode())
                    while True:
                        line=stream.readline()
                        if not line:raise RuntimeError('Relay closed')
                        message=json.loads(line)
                        if message.get('id')==id:return message
                results['initialize']=rpc(1,'initialize',{'protocolVersion':'2024-11-05','capabilities':{},'clientInfo':{'name':'baseline-acceptance','version':'1'}})
                results['tools']=rpc(2,'tools/list',{})
                results['wait']=rpc(3,'tools/call',{'name':'dv','arguments':{'verb':'wait','args':{'target':'must-reject','timeout_ms':500}}})
                results['snapshot']=rpc(4,'tools/call',{'name':'dv','arguments':{'verb':'snapshot','args':{'provider':'ad','window_id':wid,'interactive_only':False}}})
                def receipt(response):
                    result=response.get('result',{})
                    if result.get('structuredContent'):return result['structuredContent']
                    return json.loads(next(x['text'] for x in result.get('content',[]) if x.get('type')=='text'))
                wr=receipt(results['wait']);sr=receipt(results['snapshot'])
                rr=next(x for x in sr.get('observed',{}).get('refs',[]) if x.get('role')=='textfield')
                results['write']=rpc(5,'tools/call',{'name':'dv','arguments':{'verb':'set_value','args':{'provider':'ad','window_id':wid,'ref':rr['ref'],'value':'mcp-'+tag}}})
                written=receipt(results['write'])
                return {'initialize':bool(results['initialize'].get('result')),'tools':set(x['name'] for x in results['tools'].get('result',{}).get('tools',[]))=={'dv','dv_verbs'},'wait_contract':not wr.get('ok') and wr.get('error',{}).get('code')=='invalid_args','snapshot':sr.get('ok') is True,'write':written.get('ok') is True,'native_effect':read_edit(edit)=='mcp-'+tag,'authenticated_identity':written.get('caller')==report['cases'][1]['evidence']['a']['caller']},results
            finally:
                stream.close();sock.close()
        case('live_mcp_relay',mcp)
    except Exception:report['fatal_error']=traceback.format_exc()
    finally:
        report['cleanup_verified']=fixture.close() if fixture else True
        if original and U.IsWindow(original):U.SetForegroundWindow(original)
        report['completed']=True
        report['ok']=bool(report['cases']) and all(x['passed'] for x in report['cases']) and report['cleanup_verified'] and 'fatal_error' not in report;save()
        print(json.dumps({'report':str(OUT/'live.json'),'ok':report['ok'],'cases':len(report['cases']),'failed':[x['name'] for x in report['cases'] if not x['passed']],'cleanup':report['cleanup_verified']}),flush=True)
    return 0 if report['ok'] else 1

if __name__=='__main__':raise SystemExit(main())

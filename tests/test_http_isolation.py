"""Authenticated HTTP concurrency tests on an ephemeral local server."""
import json
import socketserver
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from dv import auth,events
from dv.entry import http
from dv.app import App
from dv.providers.fake import FakeProvider
from dv.ref import ElementRecord

class HTTPIsolationTests(unittest.TestCase):
    def setUp(self):
        self.saved=(http._app,http._AUTH,http._GUARD)
        self.tmp=tempfile.TemporaryDirectory()
        self.store=auth.KeyStore(Path(self.tmp.name)/'keys.json')
        self.a,_=self.store.create('a',['gui','shell'])
        self.b,_=self.store.create('b',['gui','shell'])
        f=FakeProvider(name='ad',capabilities={'snapshot','click'})
        f.with_elements('snapshot',[ElementRecord(handle='h1',role='button',name='private')]);f.dispatch_ok('click')
        http._app=App(providers={'ad':f});http._AUTH=self.store;http._GUARD=auth.Guard(self.store)
        class Server(socketserver.ThreadingTCPServer):daemon_threads=True;allow_reuse_address=True
        self.server=Server(('127.0.0.1',0),http.DVHTTPHandler)
        self.server.config_path='unused';self.server._active=threading.Semaphore(20)
        self.t=threading.Thread(target=self.server.serve_forever,daemon=True);self.t.start()
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.t.join()
        http._app,http._AUTH,http._GUARD=self.saved;self.tmp.cleanup()
    def request(self,key,verb,args=None,idem=None):
        headers={'Content-Type':'application/json'}
        if key:headers['X-API-Key']=key
        if idem:headers['Idempotency-Key']=idem
        req=urllib.request.Request('http://127.0.0.1:'+str(self.server.server_address[1])+'/call',data=json.dumps({'verb':verb,'args':args or {}}).encode(),headers=headers)
        try:r=urllib.request.urlopen(req,timeout=5)
        except urllib.error.HTTPError as e:r=e
        with r:return r.status,json.load(r)
    def test_foreign_ref_and_self_claim_rejected(self):
        _,x=self.request(self.a,'snapshot',{'session':'same'})
        ref=x['observed']['refs'][0]['ref']
        _,x=self.request(self.b,'click',{'caller':'a','session':'same','ref':ref})
        self.assertFalse(x['ok']);self.assertEqual(x['error']['code'],'stale_ref')
        self.assertTrue(self.request(self.a,'click',{'session':'same','ref':ref})[1]['ok'])
    def test_final_key_revocation_and_file_deletion_fail_closed(self):
        self.store.revoke(caller='a');self.store.revoke(caller='b')
        self.assertEqual(self.request(None,'snapshot')[0],401)
        self.store.path.unlink();self.store.reload()
        self.assertEqual(self.request(None,'snapshot')[0],401)
    def test_elevated_scope_checked_before_cached_result(self):
        self.request(self.a,'snapshot',idem='reused')
        self.assertEqual(self.request(self.a,'shell_run',{'elevated':True,'command':'echo no'},idem='reused')[0],403)
    def test_simultaneous_reads_are_complete_and_private(self):
        result=[]
        ts=[threading.Thread(target=lambda key=key:result.append(self.request(key,'snapshot',{'nonce':'concurrent'}))) for key in [self.a,self.a,self.b]]
        for t in ts:t.start()
        for t in ts:t.join()
        self.assertEqual(len(result),3);self.assertTrue(all(code==200 and r.get('ok') for code,r in result))
    def test_events_private_live_and_replay(self):
        bus=events.EventBus();a=bus.subscribe('a');b=bus.subscribe('b')
        bus.publish('private',{'secret':'a'},caller='a');bus.publish('private',{'secret':'unowned'})
        self.assertIsNotNone(a.get(.01));self.assertIsNone(b.get(.01))
        bus.publish('private',{'secret':'b'},caller='b')
        replay=bus.subscribe('a',last_event_id=1)
        self.assertIsNone(replay.get(.01))
        bus.unsubscribe(a);bus.unsubscribe(b);bus.unsubscribe(replay)

    def test_shell_progresses_while_desktop_owned(self):
        app=http._app
        app._write_lock.acquire()
        try:
            code,r=self.request(self.a,'shell_run',{'command':'echo independent','timeout_s':3})
            self.assertEqual(code,200);self.assertEqual(r.get('exit_code'),0)
        finally:app._write_lock.release()

    def test_idempotency_fingerprint_conflict(self):
        self.request(self.a,'snapshot',{'nonce':'first'},idem='fingerprint-test')
        self.assertEqual(self.request(self.a,'snapshot',{'nonce':'other'},idem='fingerprint-test')[0],409)

    def endpoint(self,path,key,body=None):
        req=urllib.request.Request('http://127.0.0.1:'+str(self.server.server_address[1])+path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'X-API-Key':key,'Content-Type':'application/json'})
        try:r=urllib.request.urlopen(req,timeout=5)
        except urllib.error.HTTPError as e:r=e
        with r:return r.status,json.load(r)

    def test_async_queue_cancel_and_ownership(self):
        app=http._app;app._write_lock.acquire()
        try:
            code,x=self.endpoint('/requests',self.a,{'verb':'snapshot'})
            self.assertEqual(code,202);rid=x['request']['id']
            self.assertEqual(self.endpoint('/requests/'+rid,self.b)[0],404)
            self.assertEqual(self.endpoint('/requests/'+rid,self.a)[1]['request']['state'],'queued')
            self.assertEqual(self.endpoint('/requests/'+rid+'/cancel',self.a,{})[1]['request']['state'],'cancelled')
        finally:app._write_lock.release()

    def test_sync_request_query_and_identity(self):
        _,r=self.request(self.a,'snapshot',{'nonce':'tracked'})
        self.assertEqual(self.endpoint('/requests/'+r['request_id'],self.a)[1]['request']['state'],'succeeded')
        identity=self.endpoint('/identity',self.a)[1]
        self.assertEqual(identity['caller'],'a');self.assertTrue(identity['authenticated'])

    def test_remote_mcp_uses_gateway_identity(self):
        from dv.entry.remote import RemoteApp
        from dv.entry.mcp import Entry
        remote=RemoteApp('http://127.0.0.1:'+str(self.server.server_address[1]),self.a)
        receipt=Entry(remote,caller='forged').call_dv({'verb':'snapshot'})
        self.assertTrue(receipt['ok']);self.assertEqual(receipt['caller'],'a')
        self.assertIn('request_id',receipt)

    def test_caller_idle_collection_preserves_active(self):
        app=http._app
        app.for_caller('old');app.for_caller('busy');app._caller_used={'old':0,'busy':0}
        app._caller_active['busy']=1
        self.assertEqual(app.caller_stats()['retained'],1)
        self.assertNotIn('old',app._callers);self.assertIn('busy',app._callers)
if __name__=='__main__':unittest.main()

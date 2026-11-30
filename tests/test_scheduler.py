import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from dv.scheduler import DesktopQueue
from dv.app import App
from dv.chain import ChainRunner
from dv.providers.fake import FakeProvider
from dv.provider import ProviderResult
from dv.ref import ElementRecord
from dv.middleware import RetryPolicy


class SchedulingTests(unittest.TestCase):
    def queue(self):
        return DesktopQueue(lock_path=Path(tempfile.mkdtemp())/'desktop.lock')

    def test_fifo_reentrant(self):
        q=self.queue();order=[];q.acquire();q.acquire();q.release()
        def work(i):
            with q:order.append(i)
        threads=[]
        for i in range(4):
            t=threading.Thread(target=work,args=(i,));t.start();threads.append(t)
            while q.describe()['waiting']!=i+1:time.sleep(.001)
        q.release()
        for t in threads:t.join(2)
        self.assertEqual(order,list(range(4)))

    def test_timeout_cancel_capacity_and_release(self):
        q=self.queue();q.capacity=1;q.acquire();result=[];cancel=threading.Event()
        def waiting():
            try:q.acquire(cancel=cancel)
            except Exception as e:result.append(e.code)
        t=threading.Thread(target=waiting);t.start()
        while not q.describe()['waiting']:time.sleep(.001)
        def rejected():
            try:q.acquire()
            except Exception as e:result.append(e.code)
        x=threading.Thread(target=rejected);x.start();x.join();cancel.set();t.join(2)
        self.assertEqual(result,['denied','denied']);q.release()
        with q:pass

    def test_cross_process_lock_and_crash_release(self):
        q=self.queue();q.acquire()
        code='from dv.scheduler import DesktopQueue;import sys; q=DesktopQueue(lock_path=sys.argv[1]);print(q.acquire(timeout=.1),flush=True)'
        r=subprocess.run([sys.executable,'-c',code,str(q.path)],capture_output=True,text=True,timeout=5)
        self.assertEqual(r.stdout.strip(),'False');q.release()
        code='from dv.scheduler import DesktopQueue;import sys,time;q=DesktopQueue(lock_path=sys.argv[1]);q.acquire();print("ready",flush=True);time.sleep(60)'
        p=subprocess.Popen([sys.executable,'-c',code,str(q.path)],stdout=subprocess.PIPE,text=True)
        try:
            self.assertEqual(p.stdout.readline().strip(),'ready');p.kill();p.wait(3)
            self.assertTrue(q.acquire(timeout=1));q.release()
        finally:
            if p.poll() is None:p.kill();p.wait()
            p.stdout.close()

    def app(self):
        f=FakeProvider(name='ad',capabilities={'snapshot','click','key_down','key_up','provider.health'})
        f.with_elements('snapshot',[ElementRecord(handle='secret-handle',role='button',name='OK')])
        f.dispatch_ok('click','key_down','key_up')
        return App(providers={'ad':f},retry=RetryPolicy(max_attempts=1)),f

    def test_caller_refs_sessions_caches_and_records(self):
        a,f=self.app();r=a.call('snapshot',caller='profile A',session='same')
        ref=r['observed']['refs'][0]['ref']
        self.assertFalse(a.call('click',caller='profile B',session='same',ref=ref)['ok'])
        self.assertTrue(a.call('click',caller='profile A',session='same',ref=ref)['ok'])
        aa=a.for_caller('profile A');bb=a.for_caller('profile B')
        self.assertIsNot(aa.store,bb.store);self.assertIsNot(aa._window_cache,bb._window_cache)
        self.assertIsNot(aa.recorder,bb.recorder)
        sessions=[args['session'] for verb,args in f.calls if verb=='snapshot']
        self.assertTrue(sessions[0].startswith('dv-'))

    def test_chain_blocks_other_desktop_calls(self):
        a,f=self.app();entered=threading.Event();release=threading.Event();order=[]
        original=f.call
        def call(verb,args):
            order.append(verb)
            if verb=='snapshot':entered.set();release.wait(2)
            return original(verb,args)
        f.call=call
        t=threading.Thread(target=lambda:ChainRunner(a).run([{'verb':'snapshot'},{'verb':'click'}],caller='a'))
        t.start();self.assertTrue(entered.wait(2))
        b=threading.Thread(target=lambda:a.call('key_down',caller='b',combo='ctrl'));b.start();time.sleep(.05)
        self.assertEqual(order,['snapshot']);release.set();t.join(3);b.join(3)
        self.assertEqual(order[:3],['snapshot','click','key_down'])

    def test_cleanup_for_unexecuted_key_up(self):
        steps=[{'verb':'key_down','args':{'combo':'ctrl'}},{'verb':'key_up','args':{'combo':'ctrl'}}]
        cleanup=ChainRunner.derive_cleanup(steps,[{'ok':True}])
        self.assertEqual(cleanup[0]['args']['combo'],'ctrl')

    def test_metadata_bypasses_desktop_lease(self):
        a,f=self.app();f.dispatch_ok('provider.health');a._write_lock.acquire();done=threading.Event()
        t=threading.Thread(target=lambda:(a.call('provider.health',caller='b'),done.set()));t.start()
        try:self.assertTrue(done.wait(1))
        finally:a._write_lock.release();t.join()

    def test_mcp_timeout_removes_waiting_work(self):
        from dv.entry.mcp import Entry
        a,f=self.app();entry=Entry(a,caller='timeout-profile');entry.timeout_s=.05
        a._write_lock.acquire()
        try:
            r=entry._run_with_timeout(lambda:entry.call_dv({'verb':'click'}))
            self.assertFalse(r['ok']);time.sleep(.1)
        finally:a._write_lock.release()
        time.sleep(.05)
        self.assertEqual(f.calls,[])

    def test_unknown_ref_never_refreshes_foreign_caller(self):
        a,f=self.app();a.retry=RetryPolicy(max_attempts=2)
        a.call('snapshot',caller='a')
        before=len(f.calls)
        self.assertFalse(a.call('click',caller='b',ref='Runknown')['ok'])
        self.assertEqual(len(f.calls),before)

if __name__=='__main__':unittest.main()

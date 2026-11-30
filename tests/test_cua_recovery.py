"""Regression coverage for session recovery and ambiguous action outcomes."""
import json
import unittest
from dv.app import App
from dv.errors import VerbError
from dv.providers.base import CliError
from dv.providers.cua import CuaDriverProvider


class TestCuaRecovery(unittest.TestCase):
    def provider(self):
        p=CuaDriverProvider('unused.exe',session='unit')
        p._session_ready=True
        return p

    def test_ended_read_restarts_exact_explicit_session(self):
        p=self.provider();calls=[]
        def run(argv,timeout_s=None):
            tool=argv[1];payload=json.loads(argv[2]);calls.append((tool,payload))
            if tool=='start_session':return {'active':True}
            if len([x for x in calls if x[0]=='get_window_state'])==1:raise CliError('session has ended')
            return {'elements':[]}
        p.run_json=run
        self.assertTrue(p.call('snapshot',{'pid':1,'window_id':2,'session':'explicit'}).ok)
        self.assertEqual([x[1]['session'] for x in calls],['explicit']*3)
        self.assertIn('explicit',p.recovery_version_sessions)

    def test_lost_write_reply_never_replayed_by_app(self):
        for message in ('timeout','session has ended'):
            with self.subTest(message=message):
                p=self.provider();actions=[]
                def run(argv,timeout_s=None):
                    if argv[1]=='start_session':return {'active':True}
                    actions.append(argv[1]);raise CliError(message)
                p.run_json=run
                app=App(providers={'cua':p},order=['cua'])
                receipt=app.call('scroll',provider='cua',pid=1,window_id=2,direction='down',amount=1)
                self.assertFalse(receipt['ok'])
                self.assertEqual(receipt['error']['code'],'provider_unavailable')
                self.assertIs(receipt['error']['details']['auto_retry'],False)
                self.assertEqual(actions,['scroll'])

    def test_missing_lifecycle_rejects_token_before_action(self):
        p=self.provider();calls=[]
        def run(argv,timeout_s=None):
            calls.append(argv[1])
            return {'code':'session_not_started'} if argv[1]=='get_session' else {'active':True}
        p.run_json=run
        with self.assertRaises(VerbError) as cm:
            p._invoke_session('set_value',{'session':'explicit','element_token':'s00000001:1'},safe_read=False)
        self.assertEqual(cm.exception.code,'stale_ref')
        self.assertEqual(calls,['get_session','start_session'])

    def test_session_start_failure_does_not_mark_ready(self):
        p=self.provider();p._session_ready=False
        p.run_json=lambda *a,**k: {}
        with self.assertRaises(VerbError):p._ensure_session()
        self.assertFalse(p._session_ready)

    def test_recovery_scoped_to_affected_session(self):
        p=self.provider();p._tokens_by_session={'a':{'s1:1'},'b':{'s2:1'}}
        p._invalidate_session_tokens('a')
        self.assertEqual(p.recovery_version_sessions,{'a'})
        self.assertEqual(p._tokens_by_session,{'b':{'s2:1'}})
        self.assertIn('s1:1',p._invalid_tokens)
        self.assertNotIn('s2:1',p._invalid_tokens)

    def test_page_write_reply_loss_never_replayed(self):
        p=self.provider();actions=[]
        def run(argv,timeout_s=None):
            actions.append(argv[1]);raise CliError('timeout after delivery')
        p.run_json=run
        with self.assertRaises(VerbError) as cm:p._page('page_navigate',{'session':'explicit','url':'about:blank'})
        self.assertFalse(cm.exception.extras['auto_retry'])
        self.assertEqual(actions,['browser_navigate'])

    def test_structured_session_missing_read_recovers(self):
        p=self.provider();calls=[]
        def run(argv,timeout_s=None):
            calls.append(argv[1])
            if argv[1]=='start_session':return {'active':True}
            return {'code':'session_not_started'} if len(calls)==1 else {'elements':[]}
        p.run_json=run
        p._invoke_session('get_window_state',{'session':'x'},safe_read=True)
        self.assertEqual(calls,['get_window_state','start_session','get_window_state'])

    def test_recovered_ref_without_version_rejected_before_provider(self):
        p=self.provider();p.recovery_version_sessions.add(p.session)
        p.run_json=lambda *a,**k: self.fail('upstream must not run')
        r=App(providers={'cua':p}).call('set_value',provider='cua',ref='old',value='no')
        self.assertEqual(r['error']['code'],'stale_ref')
        self.assertFalse(r['error']['details']['auto_retry'])

    def test_get_after_daemon_restart_rejects_old_token(self):
        p=self.provider();calls=[]
        def run(argv,timeout_s=None):
            calls.append(argv[1])
            return {'code':'session_not_started'} if argv[1]=='get_session' else {'active':True}
        p.run_json=run
        with self.assertRaises(VerbError) as cm:
            p._read('get',{'session':'x','pid':1,'window_id':2,'_handles':{'ref':'s00000001:1'}})
        self.assertEqual(cm.exception.code,'stale_ref')
        self.assertEqual(calls,['get_session','start_session'])

    def test_get_ended_session_rejects_without_new_snapshot(self):
        p=self.provider();calls=[]
        def run(argv,timeout_s=None):
            calls.append(argv[1])
            if argv[1]=='get_session':raise CliError('session has ended')
            return {'active':True}
        p.run_json=run
        with self.assertRaises(VerbError):
            p._read('is',{'session':'x','pid':1,'window_id':2,'_handles':{'ref':'s00000001:1'}})
        self.assertEqual(calls,['get_session','start_session'])


if __name__=='__main__':unittest.main()

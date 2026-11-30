"""Regression contracts for explicit wait modes and fail-closed targeting."""
import unittest
from dv.app import App
from dv.providers.ad import AgentDesktopProvider, _b_wait
from dv.registry import load_registry


class TestWaitTargetContract(unittest.TestCase):
    def setUp(self):
        self.provider = AgentDesktopProvider('unused.exe')
        self.calls = []
        def run(argv, timeout_s=None):
            self.calls.append(argv)
            return {'ok': True, 'data': {'matched': True}}
        self.provider.run_json = run
        self.app = App(providers={'ad': self.provider}, order=['ad'])

    def test_legacy_target_rejected_before_upstream(self):
        receipt = self.app.call('wait', target='must-not-be-ignored', timeout_ms=900)
        self.assertFalse(receipt['ok'])
        self.assertEqual(receipt['error']['code'], 'invalid_args')
        self.assertIn('window', receipt['error']['message'])
        self.assertEqual(self.calls, [])

    def test_conflicting_modes_rejected_before_upstream(self):
        receipt = self.app.call('wait', window='one', text='two', timeout_ms=900)
        self.assertEqual(receipt['error']['code'], 'invalid_args')
        self.assertEqual(self.calls, [])

    def test_explicit_modes_use_timeout_flag(self):
        for key in ('window', 'text', 'element'):
            with self.subTest(key=key):
                self.assertEqual(_b_wait(self.provider, {key:'needle','timeout_ms':900}),
                                 ['wait','--'+key,'needle','--timeout','900'])

    def test_duration_mode_preserved(self):
        self.assertEqual(_b_wait(self.provider, {'timeout_ms':900}), ['wait','900'])
        self.assertEqual(_b_wait(self.provider, {}), ['wait','500'])

    def test_registry_advertises_implemented_modes(self):
        params=load_registry().get('wait').params
        self.assertIn('window|text|element', params)
        self.assertNotIn('target', params)


if __name__ == '__main__':
    unittest.main()

"""A partial snapshot after revival must discard the prior generation."""
import json
import unittest
from unittest.mock import Mock
from typing import cast

from dv.app import App
from dv.providers.base import CliError
from dv.providers.cua import CuaDriverProvider


class TestPartialRecovery(unittest.TestCase):
    def test_partial_read_invalidates_all_old_refs_even_when_token_reused(self):
        app = App(providers={'cua': CuaDriverProvider('unused.exe')})
        child = app.for_caller('test')
        provider = cast(CuaDriverProvider, child.providers['cua'])
        ended = False
        actions = []
        reads = 0

        def run(argv, timeout_s=None):
            nonlocal ended, reads
            tool = argv[1]
            if tool == 'start_session':
                ended = False
                return {'active': True}
            if ended:
                raise CliError('session has ended')
            if tool == 'get_session':
                return {'state': 'active'}
            if tool == 'get_window_state':
                reads += 1
                label = 'Old control' if reads == 1 else 'New control'
                return {'elements': [{'element_token': 's00000001:1', 'role': 'Button', 'label': label}]}
            if tool == 'set_value':
                actions.append(json.loads(argv[2]))
                return {'ok': True, 'effect': 'unverifiable'}
            if tool == 'list_windows':
                return {'windows': [{'window_id': 2, 'pid': 1}]}
            if tool == 'verify_state':
                return {'ok': True}
            self.fail(f'Unexpected command {tool}')

        provider.run_json = Mock(side_effect=run)
        def call(verb, **args):
            return app.call(verb, caller='test', provider='cua', pid=1, window_id=2, **args)

        old = call('snapshot')['observed']['refs'][0]
        ended = True
        new = call('query', query='New control')['observed']['refs'][0]
        receipt = call('set_value', ref=old['ref'], ref_version=old['ref_version'], value='wrong')
        self.assertEqual(receipt.get('error', {}).get('code'), 'stale_ref', receipt)
        self.assertEqual(actions, [])
        self.assertTrue(call('set_value', ref=new['ref'], ref_version=new['ref_version'], value='right')['ok'])
        self.assertEqual(len(actions), 1)

"""Notification adapter policy, identity and bounded scoped clear tests."""
import unittest
from typing import Any
from unittest.mock import Mock
from dv.errors import VerbError
from dv.providers.ad import AgentDesktopProvider


def ok(data):
    return {'ok': True, 'data': data}


def listed(title='owned', index=1):
    return ok({'notifications': [{'index': index, 'app_name': 'DV fixture', 'title': title}]})


class TestNotificationAdapter(unittest.TestCase):
    def provider(self, results) -> Any:
        p = AgentDesktopProvider(exe='agent-desktop.exe')
        p.run_json = Mock(side_effect=results)
        return p

    def test_identity_is_required_before_dispatch(self):
        for verb, args in [('dismiss_notification', {'index': 1}),
                           ('notification_action', {'index': 1, 'action': 'Confirm'})]:
            with self.subTest(verb=verb):
                p = self.provider([])
                with self.assertRaises(VerbError) as cm:
                    p.call(verb, args)
                self.assertEqual(cm.exception.code, 'invalid_args')
                p.run_json.assert_not_called()

    def test_both_identity_fields_are_preserved(self):
        p = self.provider([ok({})])
        p.call('dismiss_notification', {'index': 3, 'expected_title': 'Exact', 'expected_app': 'DV fixture'})
        self.assertEqual(p.run_json.call_args.args[0],
                         ['dismiss-notification', '3', '--expected-title', 'Exact', '--expected-app', 'DV fixture'])

    def test_invalid_indices_fail_before_dispatch(self):
        for value in [None, 0, -1, 1.5, True, '', '0', '1.0', 'abc', '١']:
            with self.subTest(index=value):
                p = self.provider([])
                with self.assertRaises(VerbError) as cm:
                    p.call('dismiss_notification', {'index': value, 'expected_title': 'owned'})
                self.assertEqual(cm.exception.code, 'invalid_args')
                p.run_json.assert_not_called()

    def test_empty_action_is_rejected(self):
        p = self.provider([])
        with self.assertRaises(VerbError):
            p.call('notification_action', {'index': 1, 'action': '  ', 'expected_title': 'owned'})
        p.run_json.assert_not_called()

    def test_explicit_notification_foreground_is_per_call(self):
        p = self.provider([ok({}), ok({})])
        p.call('dismiss_notification', {'index': 1, 'expected_title': 'owned', 'foreground': True})
        p.call('list_notifications', {})
        self.assertIn('--headed', p.run_json.call_args_list[0].args[0])
        self.assertNotIn('--headed', p.run_json.call_args_list[1].args[0])
        self.assertFalse(p.headed)

    def test_foreground_does_not_enable_unrelated_verbs(self):
        p = self.provider([ok({})])
        p.call('status', {'foreground': True})
        self.assertNotIn('--headed', p.run_json.call_args.args[0])

    def test_truthy_string_does_not_enable_foreground(self):
        p = self.provider([ok({})])
        p.call('list_notifications', {'foreground': 'true'})
        self.assertNotIn('--headed', p.run_json.call_args.args[0])

    def test_scoped_clear_drains_revealed_rows_and_retains_scope(self):
        p = self.provider([listed('new'), ok({'dismissed_count': 1}), listed('old'),
                           ok({'dismissed_count': 1}), ok({'notifications': []})])
        r = p.call('dismiss_all_notifications', {'app': 'DV fixture', 'foreground': True, 'session': 'fixture'})
        self.assertTrue(r.ok)
        self.assertEqual(r.data, {'dismissed_count': 2, 'remaining_count': 0, 'rounds': 2, 'complete': True})
        for call in p.run_json.call_args_list:
            argv = call.args[0]
            self.assertIn('--app', argv)
            self.assertEqual(argv[argv.index('--app') + 1], 'DV fixture')
            self.assertIn('--headed', argv)
            self.assertIn('fixture', argv)

    def test_empty_scoped_clear_does_not_dispatch_a_mutation(self):
        p = self.provider([ok({'notifications': []})])
        r = p.call('dismiss_all_notifications', {'app': 'DV fixture', 'foreground': True})
        self.assertTrue(r.ok)
        self.assertEqual(r.data['dismissed_count'], 0)
        self.assertEqual(p.run_json.call_args.args[0][0], 'list-notifications')
        self.assertEqual(p.run_json.call_count, 1)

    def test_scoped_clear_no_progress_stops_without_resending(self):
        p = self.provider([listed(), ok({'dismissed_count': 1}), listed(index=2)])
        r = p.call('dismiss_all_notifications', {'app': 'DV fixture', 'foreground': True})
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(p.run_json.call_count, 3)

    def test_scoped_clear_unknown_outcome_is_not_retried(self):
        p = self.provider([listed(), {'ok': False, 'error': {'code': 'TIMEOUT', 'message': 'lost outcome'}}])
        r = p.call('dismiss_all_notifications', {'app': 'DV fixture', 'foreground': True})
        self.assertFalse(r.ok)
        self.assertFalse(r.retryable)
        self.assertEqual(p.run_json.call_count, 2)

    def test_scoped_partial_failures_are_not_success(self):
        p = self.provider([listed(), ok({'dismissed_count': 1, 'failures': ['survivor']})])
        r = p.call('dismiss_all_notifications', {'app': 'DV fixture', 'foreground': True})
        self.assertFalse(r.ok)
        self.assertEqual(p.run_json.call_count, 2)

    def test_unscoped_clear_keeps_single_upstream_call(self):
        p = self.provider([ok({'dismissed_count': 2})])
        self.assertTrue(p.call('dismiss_all_notifications', {'foreground': True}).ok)
        self.assertEqual(p.run_json.call_args.args[0], ['dismiss-all-notifications', '--headed'])

    def test_default_headless_clear_never_enters_drain_loop(self):
        p = self.provider([{'ok': False, 'error': {'code': 'POLICY_DENIED', 'message': 'headless'}}])
        self.assertFalse(p.call('dismiss_all_notifications', {'app': 'DV fixture'}).ok)
        self.assertEqual(p.run_json.call_args.args[0], ['dismiss-all-notifications', '--app', 'DV fixture'])


if __name__ == '__main__':
    unittest.main()

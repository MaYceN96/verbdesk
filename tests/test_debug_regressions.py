import threading
import time
import unittest

from dv.entry.http import _DedupStore
from dv.providers.cua import _page_elements


class DedupRegressionTests(unittest.TestCase):
    def test_inflight_read_waits_for_complete_receipt(self):
        store = _DedupStore()
        self.assertIsNone(store.hit('caller', 'snapshot', {'x': 1}))
        result = []

        def wait_for_owner():
            result.append(store.hit('caller', 'snapshot', {'x': 1}))

        thread = threading.Thread(target=wait_for_owner)
        thread.start()
        time.sleep(0.02)
        self.assertTrue(thread.is_alive())
        store.store('caller', 'snapshot', {'x': 1}, {'ok': True, 'verified': True})
        thread.join(1)
        self.assertEqual(result, [{'ok': True, 'verified': True, '_dedup': True, 'elapsed_ms': 0}])

    def test_failed_owner_can_be_retried(self):
        store = _DedupStore()
        self.assertIsNone(store.hit('caller', 'snapshot', {'x': 1}))
        store.discard('caller', 'snapshot', {'x': 1})
        self.assertIsNone(store.hit('caller', 'snapshot', {'x': 1}))

    def test_write_is_not_deduplicated_at_http_policy_boundary(self):
        from dv.app import WRITE_VERBS
        self.assertIn('press', WRITE_VERBS)
        self.assertIn('click', WRITE_VERBS)


class SemanticV2RegressionTests(unittest.TestCase):
    def test_role_name_refs_are_registered(self):
        elements = _page_elements({'refs': [
            {'ref': 'p1:0', 'role': 'button', 'name': '提交'},
            {'ref': 'p1:1', 'role': 'textbox', 'name': '评论'},
        ]})
        self.assertEqual([(e.handle, e.role, e.name) for e in elements], [
            ('p1:0', 'button', '提交'), ('p1:1', 'textbox', '评论')
        ])

    def test_content_refs_and_fallback_text_are_supported(self):
        elements = _page_elements({'content_refs': [
            {'element_token': 'p2:0', 'type': 'link', 'text': '详情'},
        ]})
        self.assertEqual(len(elements), 1)
        self.assertEqual(elements[0].handle, 'p2:0')
        self.assertEqual(elements[0].role, 'link')
        self.assertEqual(elements[0].name, '详情')

    def test_duplicate_page_elements_get_distinct_anchors(self):
        elements = _page_elements({'refs': [
            {'ref': 'p4:0', 'role': 'button', 'name': '删除'},
            {'ref': 'p4:1', 'role': 'button', 'name': '删除'},
        ]})
        self.assertEqual(len(elements), 2)
        self.assertNotEqual(elements[0].anchor, elements[1].anchor)
        self.assertIn('sibling:0', elements[0].parent_path)
        self.assertIn('sibling:1', elements[1].parent_path)
        from dv.ref import AnchorStore
        store = AnchorStore()
        refs = store.register_snapshot('cua', elements)
        self.assertEqual(len(refs), 2)
        self.assertEqual(store.resolve('cua', refs[0].ref).handle, 'p4:0')
        self.assertEqual(store.resolve('cua', refs[1].ref).handle, 'p4:1')

    def test_legacy_refs_are_unchanged(self):
        elements = _page_elements({'refs': [
            {'ref': 'p3:0', 'node': 'button', 'label': '保存'},
        ]})
        self.assertEqual(elements[0].role, 'button')
        self.assertEqual(elements[0].name, '保存')


if __name__ == '__main__':
    unittest.main()

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from dv.requests import RequestCapacityError, RequestStore


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class RequestStoreTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = RequestStore(max_records=4, ttl_seconds=10,
                                  clock=self.clock, wall_clock=self.clock)

    def create(self, caller='alice'):
        return self.store.create(caller, 'click')['id']

    def test_states_result_and_timing(self):
        rid = self.create()
        self.assertEqual(self.store.get(rid, 'alice')['state'], 'queued')
        self.clock.advance(2)
        self.assertTrue(self.store.mark_running(rid))
        self.assertFalse(self.store.mark_running(rid))
        self.clock.advance(3)
        result = {'ok': True, 'observed': {'items': [1]}}
        done = self.store.finish(rid, result)
        self.assertEqual(done['state'], 'succeeded')
        self.assertEqual(done['created_at'], 100)
        self.assertEqual(done['started_at'], 102)
        self.assertEqual(done['finished_at'], 105)
        self.assertEqual(done['queue_ms'], 2000)
        self.assertEqual(done['execution_ms'], 3000)
        result['observed']['items'].append(2)
        done['result']['observed']['items'].append(3)
        self.assertEqual(self.store.get(rid, 'alice')['result']['observed']['items'], [1])
        self.clock.advance(1)
        repeated = self.store.finish(rid, {'ok': False})
        self.assertEqual(repeated['result']['ok'], True)
        self.assertEqual(repeated['execution_ms'], 3000)
        self.assertEqual(self.store.cancel(rid, 'alice')['cancellation_requested'], False)
        failed = self.create()
        self.store.mark_running(failed)
        self.assertEqual(self.store.finish(failed, {'ok': False})['state'], 'failed')
        early = self.create()
        self.assertEqual(self.store.finish(early, {'ok': False})['state'], 'failed')

    def test_foreign_and_missing_are_denied_without_changes(self):
        rid = self.create()
        self.create('bob')
        for caller in ('bob', '', None):
            for operation in (self.store.get, self.store.cancel):
                with self.assertRaises(KeyError):
                    operation(rid, caller)
        with self.assertRaises(KeyError):
            self.store.get('missing', 'alice')
        self.assertEqual(len(self.store.list('alice')), 1)
        self.assertEqual(len(self.store.list('bob')), 1)
        self.assertEqual(self.store.stats('bob')['total'], 1)
        self.assertEqual(self.store.stats('nobody')['total'], 0)
        self.assertFalse(self.store.get(rid, 'alice')['cancellation_requested'])
        snapshot = self.store.list('alice')[0]
        snapshot['state'] = 'failed'
        self.assertEqual(self.store.get(rid, 'alice')['state'], 'queued')

    def test_cancel_queued_prevents_admission_and_retains_receipt(self):
        rid = self.create()
        token = self.store.cancellation(rid)
        self.clock.advance(2)
        cancelled = self.store.cancel(rid, 'alice')
        self.assertEqual(cancelled['state'], 'cancelled')
        self.assertTrue(cancelled['cancellation_requested'])
        self.assertTrue(token.is_set())
        self.assertTrue(token.wait(0))
        self.assertFalse(token.mark_running())
        self.assertFalse(self.store.mark_running(rid))
        self.clock.advance(1)
        done = self.store.finish(rid, {'ok': False, 'error': 'cancelled'})
        self.assertEqual(done['result']['error'], 'cancelled')
        self.assertEqual(done['finished_at'], 102)
        self.assertEqual(done['queue_ms'], 2000)
        self.assertEqual(done['execution_ms'], 0)

    def test_running_cancellation_does_not_claim_work_stopped(self):
        for ok in (True, False):
            with self.subTest(ok=ok):
                rid = self.create()
                token = self.store.cancellation(rid)
                self.assertTrue(token.mark_running())
                token.set()
                record = self.store.get(rid, 'alice')
                self.assertEqual(record['state'], 'running')
                self.assertTrue(record['cancellation_requested'])
                self.assertIsNone(record['finished_at'])
                self.assertEqual(self.store.finish(rid, {'ok': ok})['state'],
                                 'succeeded' if ok else 'failed')
        rid = self.create()
        self.store.mark_running(rid)
        self.store.cancel(rid, 'alice')
        self.assertEqual(self.store.finish(rid, {'ok': False}, executed=False)['state'], 'cancelled')

    def test_running_cancellation_retains_capacity_until_underlying_finishes(self):
        store = RequestStore(max_records=1, ttl_seconds=0, clock=self.clock)
        rid = store.create('alice', 'click')['id']
        store.mark_running(rid)
        store.cancel(rid, 'alice')
        self.clock.advance(1000)
        with self.assertRaises(RequestCapacityError):
            store.create('bob', 'click')
        self.assertEqual(store.get(rid, 'alice')['state'], 'running')
        store.finish(rid, {'ok': True})
        store.create('bob', 'click')

    def test_disconnect_combines_with_event_and_latches(self):
        disconnected = threading.Event()
        rid = self.create()
        token = self.store.cancellation(rid, external=disconnected.is_set)
        self.assertFalse(token.is_set())
        self.assertFalse(token.wait(0))
        disconnected.set()
        self.assertTrue(token.wait(.1))
        disconnected.clear()
        self.assertTrue(token.is_set())
        self.assertFalse(token.mark_running())
        self.assertEqual(self.store.get(rid, 'alice')['state'], 'cancelled')
        rid = self.create()
        token = self.store.cancellation(rid, external=disconnected.is_set)
        self.assertTrue(token.mark_running())
        disconnected.set()
        self.assertTrue(token.is_set())
        self.assertEqual(self.store.get(rid, 'alice')['state'], 'running')
        self.assertEqual(self.store.finish(rid, {'ok': True})['state'], 'succeeded')

    def test_capacity_evicts_oldest_completion_only(self):
        first, second, third, fourth = [self.create() for _ in range(4)]
        with self.assertRaises(RequestCapacityError):
            self.create()
        self.store.mark_running(first)
        self.store.finish(third, {'ok': False})
        self.clock.advance(1)
        self.store.finish(second, {'ok': False})
        new = self.create()
        with self.assertRaises(KeyError):
            self.store.get(third, 'alice')
        self.assertEqual({r['id'] for r in self.store.list('alice')}, {first, second, fourth, new})

    def test_ttl_uses_completion_and_never_expires_active(self):
        queued, running, done = [self.create() for _ in range(3)]
        self.store.mark_running(running)
        self.clock.advance(100)
        self.store.finish(done, {'ok': False})
        self.clock.advance(9)
        self.assertEqual(len(self.store.list('alice')), 3)
        self.clock.advance(1)
        self.assertEqual({r['id'] for r in self.store.list('alice')}, {queued, running})
        with self.assertRaises(KeyError):
            self.store.get(done, 'alice')
        self.assertEqual(self.store.stats('alice')['total'], 2)

    def test_ttl_cleanup_on_create_and_expired_token(self):
        store = RequestStore(max_records=1, ttl_seconds=1, clock=self.clock)
        rid = store.create('alice', 'click')['id']
        token = store.cancellation(rid)
        token.set()
        self.clock.advance(1)
        store.create('bob', 'click')
        token.set()
        self.assertFalse(token.mark_running())
        self.assertEqual(store.stats('alice')['total'], 0)

    def test_concurrent_capacity_and_cancel_admission_race(self):
        store = RequestStore(max_records=8)
        barrier = threading.Barrier(24)
        def create(_):
            barrier.wait(timeout=5)
            try:
                return store.create('alice', 'click')['id']
            except RequestCapacityError:
                return None
        with ThreadPoolExecutor(max_workers=24) as pool:
            ids = [rid for rid in pool.map(create, range(24)) if rid is not None]
        self.assertEqual(len(set(ids)), 8)
        self.assertEqual(store.stats('alice')['total'], 8)
        for _ in range(40):
            race_store = RequestStore(max_records=1)
            rid = race_store.create('alice', 'click')['id']
            barrier = threading.Barrier(2)
            def run():
                barrier.wait(timeout=5)
                return race_store.mark_running(rid)
            def cancel():
                barrier.wait(timeout=5)
                return race_store.cancel(rid, 'alice')
            with ThreadPoolExecutor(max_workers=2) as pool:
                running = pool.submit(run)
                cancelled = pool.submit(cancel)
                admitted = running.result(timeout=5)
                cancelled.result(timeout=5)
            record = race_store.get(rid, 'alice')
            self.assertTrue(record['cancellation_requested'])
            self.assertEqual(record['state'], 'running' if admitted else 'cancelled')
            done = race_store.finish(rid, {'ok': True})
            self.assertEqual(done['state'], 'succeeded' if admitted else 'cancelled')

    def test_configuration_and_worker_contract(self):
        for capacity in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                RequestStore(max_records=capacity)
        for ttl in (-1, float('inf'), float('nan')):
            with self.assertRaises(ValueError):
                RequestStore(ttl_seconds=ttl)
        for caller, verb in (('', 'click'), ('alice', ''), (None, 'click')):
            with self.assertRaises(ValueError):
                self.store.create(caller, verb)
        rid = self.create()
        with self.assertRaises(ValueError):
            self.store.finish(rid, {'ok': True}, executed=True)
        self.assertEqual(self.store.get(rid, 'alice')['state'], 'queued')


if __name__ == '__main__':
    unittest.main()

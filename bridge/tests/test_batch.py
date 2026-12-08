import concurrent.futures
import hashlib
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path

from zotero_codex_bridge.errors import BridgeError, Cancelled
from zotero_codex_bridge.storage import Store
from zotero_codex_bridge.translation import TranslationService, TOKENS


class Client:
    def __init__(self, mode="ok"):
        self.calls = []
        self.mode = mode
        self.closed = False

    def translate_batch(self, rows, model):
        self.calls.append([r["id"] for r in rows])
        if self.mode == "batch_timeout" or (self.mode == "timeout" and len(self.calls) == 1):
            raise BridgeError("CODEX_TIMEOUT", "timeout", True)
        result = [{"id": r["id"], "text": "完整中文译文 " + " ".join(TOKENS.findall(r["text"]))} for r in reversed(rows)]
        if self.mode == "missing" and len(self.calls) == 1:
            return result[:-1] + [{"id": "unknown", "text": "错误编号"}, {"id": 1, "text": "错误编号"}]
        if self.mode == "duplicate" and len(self.calls) == 1:
            return result + [result[-1]]
        if self.mode == "placeholder" and len(self.calls) == 1:
            result[-1]["text"] = "缺少公式的中文译文"
        return result

    def translate(self, text, model):
        self.calls.append([text])
        return "完整中文译文 " + " ".join(TOKENS.findall(text))

    def close(self):
        self.closed = True


def source_row(index):
    return f"Scientific paragraph number {index} with formula {{v{index}}}."


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name))
        self.addCleanup(self.store.close)

    def service(self, factory, document="document", **kwargs):
        service = TranslationService(self.store, factory, document, "model", **kwargs)
        self.addCleanup(service.close)
        return service

    def run_rows(self, service, count=8):
        with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(service.translate, map(source_row, range(count))))

    def test_large_batch_maps_short_ids_back_to_cache_keys(self):
        client = Client()
        service = self.service(lambda: client, batch_wait=2)
        result = self.run_rows(service, 32)
        self.assertEqual(client.calls, [[str(index) for index in range(1, 33)]])
        for i, text in enumerate(result):
            self.assertIn(f"{{v{i}}}", text)
            cache_data = json.dumps(["academic-zh-v1", "document", "model", source_row(i)], ensure_ascii=False)
            key = hashlib.sha256(cache_data.encode()).hexdigest()
            self.assertEqual(self.store.cache_get(key), text)
        self.assertEqual(self.run_rows(service, 32), result)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(service.metrics()["cacheHits"], 32)

    def test_batch_dispatches_as_soon_as_token_budget_is_reached(self):
        client = Client()
        service = self.service(lambda: client, max_batch_tokens=500, batch_wait=5)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(service.translate, "A" * 749 + str(i)) for i in range(2)]
            try:
                for future in futures:
                    future.result(timeout=2)
            finally:
                service.close()
        self.assertEqual(client.calls, [["1", "2"]])

    def test_partial_errors_only_retry_bad_ids(self):
        for mode in ("missing", "duplicate", "placeholder"):
            with self.subTest(mode=mode):
                client = Client(mode)
                service = self.service(lambda: client, mode, max_batch_items=8)
                try:
                    self.run_rows(service)
                    self.assertEqual([len(c) for c in client.calls], [8, 1])
                    self.assertEqual(service.metrics()["retries"], 1)
                finally:
                    service.close()

    def test_timeout_bisects_before_falling_back_to_single_items(self):
        for mode, expected in (("timeout", [8, 4, 4]), ("batch_timeout", [8, 4, 4] + [1] * 8)):
            with self.subTest(mode=mode):
                client = Client(mode)
                service = self.service(lambda: client, mode, max_batch_items=8)
                self.assertEqual(len(self.run_rows(service)), 8)
                self.assertEqual([len(call) for call in client.calls], expected)

    def test_concurrent_workers_use_independent_clients_and_stagger_requests(self):
        interval = 0.05
        for requested, expected in ((2, 2), (9, 3)):
            with self.subTest(requested=requested):
                starts = queue.Queue()
                releases = [threading.Event() for _ in range(expected)]

                class BlockingClient(Client):
                    def translate(self, text, model):
                        slot = int(text)
                        starts.put((time.monotonic(), self, threading.get_ident(), slot))
                        if not releases[slot].wait(5):
                            raise AssertionError("Test did not release the call")
                        return super().translate(text, model)

                service = self.service(BlockingClient, str(requested), max_concurrency=requested,
                                       max_batch_items=1, min_request_interval=interval)
                with concurrent.futures.ThreadPoolExecutor(max_workers=expected) as pool:
                    futures = [pool.submit(service.translate, str(i)) for i in range(expected)]
                    try:
                        calls = [starts.get(timeout=5) for _ in range(expected)]
                        self.assertEqual(len(service.dispatchers), expected)
                        self.assertEqual(len({client for _, client, _, _ in calls}), expected)
                        self.assertEqual(len({ident for _, _, ident, _ in calls}), expected)
                        for first, second in zip(calls, calls[1:]):
                            self.assertGreaterEqual(second[0] - first[0], interval - 0.01)
                        with service.lock:
                            self.assertEqual(len(service._active_calls), expected)
                            self.assertEqual(service.waiting_since, min(service._active_calls.values()))
                            oldest = service.waiting_since
                        first_slot = calls[0][3]
                        releases[first_slot].set()
                        futures[first_slot].result(timeout=5)
                        with service.lock:
                            self.assertEqual(len(service._active_calls), expected - 1)
                            self.assertEqual(service.waiting_since, min(service._active_calls.values()))
                            self.assertGreater(service.waiting_since, oldest)
                    finally:
                        for release in releases:
                            release.set()
                    for future in futures:
                        future.result(timeout=5)
                service.close()
                self.assertTrue(all(client.closed for _, client, _, _ in calls))
                self.assertTrue(all(not dispatcher.is_alive() for dispatcher in service.dispatchers))
                self.assertIsNone(service.waiting_since)

    def test_non_retryable_errors_cancel_active_and_queued_requests(self):
        for code in ("RATE_LIMIT", "AUTH_REQUIRED"):
            with self.subTest(code=code):
                starts = queue.Queue()
                fail_now = threading.Event()
                peer_cancelled = threading.Event()
                cancel = threading.Event()
                fatal = BridgeError(code, "Stopped")

                class FailingClient(Client):
                    def translate(self, text, model):
                        starts.put(text)
                        if text == "fatal":
                            if not fail_now.wait(5):
                                raise AssertionError("Test did not trigger failure")
                            raise fatal
                        if not cancel.wait(5):
                            raise AssertionError("Peer request did not receive cancellation")
                        peer_cancelled.set()
                        raise BridgeError("OTHER_ERROR", "Concurrent failure")

                service = self.service(FailingClient, code, max_concurrency=2, max_batch_items=1, cancel=cancel)
                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                    futures = [pool.submit(service.translate, text) for text in ("fatal", "peer")]
                    try:
                        self.assertEqual({starts.get(timeout=5) for _ in range(2)}, {"fatal", "peer"})
                        futures.append(pool.submit(service.translate, "queued"))
                        with service.condition:
                            self.assertTrue(service.condition.wait_for(lambda: bool(service.pending), timeout=5))
                    finally:
                        fail_now.set()
                    for future in futures:
                        with self.assertRaises(BridgeError) as error:
                            future.result(timeout=5)
                        self.assertIs(error.exception, fatal)
                    self.assertTrue(peer_cancelled.wait(5))
                self.assertTrue(service.stopped)
                self.assertIs(service.error, fatal)
                self.assertFalse(service.pending)
                self.assertFalse(service.inflight)
                self.assertEqual(service.metrics()["requests"], 2)
                with self.assertRaises(BridgeError) as error:
                    service.translate("another paragraph")
                self.assertIs(error.exception, fatal)

    def test_recreates_dead_client_before_next_request(self):
        clients = []

        class RecoveredClient(Client):
            dead = False

            def translate(self, text, model):
                result = super().translate(text, model)
                self.dead = True
                return result

        def factory():
            client = RecoveredClient() if not clients else Client()
            clients.append(client)
            return client

        service = self.service(factory, max_batch_items=1)
        self.assertFalse(clients)
        service.translate(source_row(0))
        service.translate(source_row(1))
        self.assertEqual([client.calls for client in clients], [[[source_row(0)]], [[source_row(1)]]])
        self.assertTrue(clients[0].closed)

    def test_retry_exhaustion_stops_service(self):
        attempts = []

        class TimeoutClient(Client):
            def translate(self, text, model):
                failure = BridgeError("CODEX_TIMEOUT", "timeout", True)
                attempts.append(failure)
                raise failure

        service = self.service(TimeoutClient, max_batch_items=1)
        with self.assertRaises(BridgeError) as error:
            service.translate(source_row(0))
        self.assertEqual(len(attempts), 3)
        self.assertIs(error.exception, attempts[-1])
        self.assertIs(service.error, attempts[-1])
        self.assertTrue(service.cancel.is_set())
        self.assertTrue(service.stopped)

    def test_close_interrupts_a_worker_waiting_for_its_request_slot(self):
        pacing = threading.Event()

        class ObservedCancel(threading.Event):
            def wait(self, timeout=None):
                if timeout is not None and timeout > 2:
                    pacing.set()
                return super().wait(timeout)

        service = self.service(Client, max_batch_items=1, max_concurrency=2,
                               min_request_interval=10, cancel=ObservedCancel())
        service.translate(source_row(0))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(service.translate, source_row(1))
            try:
                self.assertTrue(pacing.wait(5))
            finally:
                service.close()
            with self.assertRaises(Cancelled):
                pending.result(timeout=5)
        self.assertEqual(service.metrics()["requests"], 1)
        self.assertFalse(service.clients)

    def test_cancel_pending_batch_wakes_waiters(self):
        service = self.service(Client)
        service.cancel.set()
        with self.assertRaises(Cancelled):
            service.translate("An English scientific paragraph")


if __name__ == "__main__":
    unittest.main()

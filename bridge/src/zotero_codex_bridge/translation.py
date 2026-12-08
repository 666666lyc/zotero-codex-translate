"""Caching and validation independent of the PDF library."""
import hashlib
import json
import re
import threading
import time
from collections import deque
from concurrent.futures import Future
from collections import Counter

from .errors import BridgeError, Cancelled

PROMPT_VERSION = "academic-zh-v1"
DEFAULT_MAX_BATCH_ITEMS = 32
DEFAULT_MAX_BATCH_TOKENS = 6000
DEFAULT_BATCH_WAIT = 0.25
MAX_ALLOWED_CONCURRENCY = 3
TOKENS = re.compile(r"\{v\d+\}|</?style(?:\s+id=['\"]\d+['\"])?\s*>|</?b\d+>")
NON_PROSE = re.compile(
    r"https?://\s*\S+|www\.\S+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"
    r"|(?:^|(?<=\s))/\S+|\S+/\S+/\S+|\b[A-Za-z0-9]+_[A-Za-z0-9_]+\b"
)
NAME_PARTICLES = {"and", "van", "von", "der", "den", "del", "della", "ter", "ten", "dos", "das", "bin", "ibn", "abu"}
CITATION_START = re.compile(
    r"^\s*(?:(?:\[\d+\]|\d+\.)\s*)?(?:[A-Z]\.\s*(?:[A-Z]\.\s*)?[A-Z][A-Za-z-]+,|[A-Z][A-Za-z-]+,\s*[A-Z]\.)"
)
CITATION_MARKER = re.compile(r"\b(?:et\s+al\.?|arXiv\s*:\s*\d|doi\s*:\s*10\.|ISBN|ISSN|preprint)\b", re.IGNORECASE)


def _prose_words(text):
    cleaned = TOKENS.sub(" ", NON_PROSE.sub(" ", text))
    return cleaned, re.findall(r"[A-Za-z]{3,}", cleaned)


def _needs_chinese(source, result):
    clean_source, source_words = _prose_words(source)
    _, result_words = _prose_words(result)
    if max(len(source_words), len(result_words)) < 5:
        return False
    # Author lists, proper-name lists, and acronym-only affiliations need no Chinese translation.
    if all(w[0].isupper() or w.lower() in NAME_PARTICLES for w in source_words) and all(
        w[0].isupper() or w.lower() in NAME_PARTICLES for w in result_words
    ):
        return False
    # Bibliographic references preserved in English are valid in academic translations.
    if CITATION_START.search(clean_source) or (
        re.match(r"^\s*(?:\[\d+\]|\d+\.)", clean_source) and CITATION_MARKER.search(clean_source)
    ):
        return False
    return True


def validate_translation(source, result):
    if not isinstance(result, str) or not result.strip():
        raise BridgeError("EMPTY_TRANSLATION", "模型返回空译文。", True)
    if Counter(TOKENS.findall(source)) != Counter(TOKENS.findall(result)):
        raise BridgeError("PLACEHOLDER_MISMATCH", "译文中的公式或样式标记损坏。", True)
    if re.search(r"[A-Za-z]{3,}", source) and not re.search(r"[\u3400-\u9fff]", result):
        # Isolated names, author lists, URLs/paths, code identifiers, and citations need no Chinese translation.
        if _needs_chinese(source, result):
            preview = " ".join(source.split())[:80]
            raise BridgeError("UNTRANSLATED", f"段落未翻译为中文：{preview}", True)
    return result


class TranslationService:
    def __init__(
        self, store, client_factory, document_hash, model, cancel=None, notify=None, cache_only=False,
        *, max_batch_items=DEFAULT_MAX_BATCH_ITEMS, max_batch_tokens=DEFAULT_MAX_BATCH_TOKENS,
        batch_wait=DEFAULT_BATCH_WAIT, max_concurrency=1, min_request_interval=0.0,
    ):
        self.store = store
        self.client_factory = client_factory
        self.document_hash = document_hash
        self.model = model
        self.cache_only = cache_only
        self.cancel = cancel or threading.Event()
        self.notify = notify or (lambda *_: None)
        self.max_batch_items = int(min(64, max(1, max_batch_items)))
        self.max_batch_tokens = int(min(16000, max(500, max_batch_tokens)))
        self.batch_wait = max(0.0, batch_wait)
        self.max_concurrency = int(min(MAX_ALLOWED_CONCURRENCY, max(1, max_concurrency)))
        self.min_request_interval = max(0.0, min_request_interval)
        self.clients = {}
        self.pace_lock = threading.Lock()
        self._next_request_at = 0.0
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.pending = deque()
        self._queued_tokens = 0
        self.inflight = {}
        self.dispatchers = []
        self.stopped = False
        self.started = time.monotonic()
        self.stats = {"paragraphs": 0, "cacheHits": 0, "requests": 0, "retries": 0, "modelSeconds": 0.0}
        self._active_calls: dict[int, float] = {}
        self.waiting_since = None
        self.error = None
        self.completed = 0

    def translate(self, source):
        # BabelDOC preparation threads share the cache and batch queue.
        key = hashlib.sha256(json.dumps([PROMPT_VERSION, self.document_hash, self.model, source], ensure_ascii=False).encode()).hexdigest()
        with self.condition:
            if self.error:
                raise self.error
            if self.cancel.is_set() or self.stopped:
                raise Cancelled()
            self.stats["paragraphs"] += 1
            cached = self.store.cache_get(key)
            if cached is not None:
                try:
                    result = validate_translation(source, cached)
                except BridgeError:
                    pass  # An invalid old entry is never treated as success.
                else:
                    self.stats["cacheHits"] += 1
                    self.completed += 1
                    self.progress("cache")
                    return result
            if self.cache_only:
                self.error = BridgeError("CACHE_INCOMPLETE", "此任务所需的有效译文缓存不完整；未调用模型，请选择正常翻译以补齐缓存。")
                raise self.error
            future = self.inflight.get(key)
            if future is None:
                future = Future()
                self.inflight[key] = future
                self.pending.append((key, source, future))
                self._queued_tokens += self.token_estimate(source)
                if not self.dispatchers:
                    for worker_id in range(self.max_concurrency):
                        dispatcher = threading.Thread(target=self._dispatch_worker, args=(worker_id,), daemon=True)
                        self.dispatchers.append(dispatcher)
                        dispatcher.start()
                self.condition.notify_all()
        while True:
            try:
                result = future.result(timeout=0.1)
                with self.lock:
                    self.completed += 1
                    self.progress()
                return result
            except TimeoutError:
                if self.cancel.is_set():
                    with self.lock:
                        raise self.error or Cancelled()

    def metrics(self):
        with self.lock:
            return {**self.stats, "modelSeconds": round(self.stats["modelSeconds"], 3),
                    "elapsedSeconds": round(time.monotonic() - self.started, 3),
                    "waitingSeconds": round(time.monotonic() - self.waiting_since, 1) if self.waiting_since else 0}

    def progress(self, stage="translating"):
        self.notify({"stage": stage, "completed": self.completed, "total": None, "metrics": self.metrics()})

    @staticmethod
    def token_estimate(text):
        # Conservative bound with no model-specific tokenizer download.
        return max(1, (len(text.encode("utf-8")) + 2) // 3)

    def _client_for(self, worker_id):
        if self.cancel.is_set():
            raise Cancelled()
        with self.lock:
            client = self.clients.get(worker_id)
        if client is None or getattr(client, "dead", False):
            self._reset_client(worker_id)
            created = self.client_factory()
            with self.lock:
                if self.stopped or self.cancel.is_set():
                    client = None
                else:
                    self.clients[worker_id] = created
                    client = created
            if client is None:
                created.close()
                raise Cancelled()
        return client

    def _wait_request_slot(self):
        with self.pace_lock:
            now = time.monotonic()
            launch_at = max(now, self._next_request_at)
            self._next_request_at = launch_at + self.min_request_interval
        if self.cancel.wait(launch_at - now):
            raise Cancelled()

    def _call(self, worker_id, batch, single=False):
        client = self._client_for(worker_id)
        self._wait_request_slot()
        start = time.monotonic()
        with self.lock:
            if self.cancel.is_set():
                raise Cancelled()
            self.stats["requests"] += 1
            self._active_calls[worker_id] = start
            self.waiting_since = min(self._active_calls.values())
        try:
            if single:
                key, text, _ = batch[0]
                return {key: client.translate(text, self.model)}
            wire_rows = []
            keys_by_id = {}
            for index, (key, text, _) in enumerate(batch, 1):
                wire_id = str(index)
                keys_by_id[wire_id] = key
                wire_rows.append({"id": wire_id, "text": text})
            rows = client.translate_batch(wire_rows, self.model)
            if not isinstance(rows, list):
                raise BridgeError("INVALID_OUTPUT", "批量译文格式不完整。", True)
            values = {}
            duplicates = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                wire_id = row.get("id")
                if not isinstance(wire_id, str) or wire_id not in keys_by_id:
                    continue
                key = keys_by_id[wire_id]
                if key in values:
                    duplicates.add(key)
                values[key] = row.get("text")
            for key in duplicates:
                values.pop(key, None)
            return values
        finally:
            with self.lock:
                self.stats["modelSeconds"] += time.monotonic() - start
                self._active_calls.pop(worker_id)
                self.waiting_since = min(self._active_calls.values(), default=None)

    def _reset_client(self, worker_id):
        with self.lock:
            client = self.clients.pop(worker_id, None)
        if client is not None:
            client.close()

    def _resolve_batch(self, worker_id, batch):
        remaining = batch
        for attempt in range(3):
            if attempt:
                with self.lock:
                    self.stats["retries"] += len(remaining)
                if self.cancel.wait(2 ** (attempt - 1)):
                    raise Cancelled()
            failed = []
            try:
                client = self._client_for(worker_id)
            except BridgeError as error:
                if not error.retryable:
                    raise
                failed.extend((row, error) for row in remaining)
                groups = []
            else:
                batch_capable = hasattr(client, "translate_batch")
                single = True
                if attempt == 0 and batch_capable and len(remaining) > 1:
                    groups = [remaining]
                    single = False
                elif attempt == 1 and batch_capable and len(remaining) > 2:
                    mid = (len(remaining) + 1) // 2
                    groups = [remaining[:mid], remaining[mid:]]
                    single = False
                else:
                    groups = [[row] for row in remaining]
            for group in groups:
                try:
                    values = self._call(worker_id, group, single=single)
                except BridgeError as error:
                    if not error.retryable:
                        raise
                    self._reset_client(worker_id)
                    failed.extend((row, error) for row in group)
                    continue
                for row in group:
                    key, text, future = row
                    try:
                        value = validate_translation(text, values.get(key))
                        self.store.cache_put(key, value)
                        with self.lock:
                            if not future.done():
                                future.set_result(value)
                    except BridgeError as error:
                        failed.append((row, error))
            if not failed:
                return
            remaining = [row for row, _ in failed]
        raise failed[0][1]

    def _dispatch_worker(self, worker_id):
        try:
            while True:
                with self.condition:
                    while not self.pending and not self.cancel.is_set():
                        self.condition.wait(0.1)
                    deadline = time.monotonic() + self.batch_wait
                    while (self.pending and len(self.pending) < self.max_batch_items
                           and self._queued_tokens < self.max_batch_tokens and not self.cancel.is_set()):
                        delay = deadline - time.monotonic()
                        if delay <= 0:
                            break
                        self.condition.wait(min(delay, 0.1))
                    if self.cancel.is_set():
                        raise Cancelled()

                    batch, tokens = [], 0
                    while self.pending and len(batch) < self.max_batch_items:
                        row = self.pending[0]
                        estimate = self.token_estimate(row[1])
                        if batch and tokens + estimate > self.max_batch_tokens:
                            break
                        batch.append(self.pending.popleft())
                        tokens += estimate
                    self._queued_tokens -= tokens
                if not batch:
                    continue
                self._resolve_batch(worker_id, batch)
                with self.lock:
                    for key, _, _ in batch:
                        self.inflight.pop(key, None)
        except BaseException as error:
            if not isinstance(error, BridgeError):
                error = BridgeError("TRANSLATION_FAILED", f"翻译调度失败：{type(error).__name__}")
            self._stop(error)
        finally:
            self._reset_client(worker_id)

    def _stop(self, error):
        with self.condition:
            if self.stopped:
                return
            if not isinstance(error, Cancelled):
                self.error = error
            self.stopped = True
            for future in self.inflight.values():
                if not future.done():
                    future.set_exception(error)
            self.inflight.clear()
            self.pending.clear()
            self._queued_tokens = 0
            self.cancel.set()
            self.condition.notify_all()

    def close(self):
        self._stop(Cancelled())
        with self.lock:
            dispatchers = list(self.dispatchers)
        for dispatcher in dispatchers:
            if dispatcher is not threading.current_thread():
                dispatcher.join(timeout=10)
        with self.lock:
            remaining = list(self.clients)
        for worker_id in remaining:
            self._reset_client(worker_id)

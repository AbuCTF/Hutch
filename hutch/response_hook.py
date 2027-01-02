import asyncio
import json
import logging
import os

import aiohttp


BODY_MAX = 1_048_576
REQUEST_MAX = 1_114_112
QUEUE_MAX = 100
_RESOURCE_TYPES = frozenset({"document", "xhr", "fetch"})
_MISSING = object()
_log = logging.getLogger(__name__)


def _resource_type(response):
    kind = getattr(response, "resource_type", None)
    if kind is None:
        kind = getattr(getattr(response, "request", None), "resource_type", None)
    return kind


def _body(response):
    value = getattr(response, "response_body", _MISSING)
    if value is _MISSING:
        value = getattr(response, "body", None)
    return value


def _utf8_prefix(value, limit):
    raw = str(value).encode("utf-8", errors="replace")[:limit]
    return raw.decode("utf-8", errors="ignore"), raw


def serialize(program_id, body, status):
    body, raw = _utf8_prefix(body, BODY_MAX)

    def encode(value):
        return json.dumps(
            {"program_id": program_id, "body": value, "status": status},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

    data = encode(body)
    if len(data) <= REQUEST_MAX:
        return data

    low, high = 0, len(raw)
    best = None
    while low <= high:
        middle = (low + high) // 2
        candidate = raw[:middle].decode("utf-8", errors="ignore")
        encoded = encode(candidate)
        if len(encoded) <= REQUEST_MAX:
            best = encoded
            low = middle + 1
        else:
            high = middle - 1
    return best


class ResponseHook:

    def __init__(self, program_id, url, token_file, *, queue_size=QUEUE_MAX, logger=None):
        self.program_id = str(program_id) if program_id is not None else None
        self.url = url
        self.token_file = os.path.expanduser(token_file) if token_file else None
        self.queue_size = queue_size
        self.dropped = 0
        self._logger = logger or _log
        self._token = None
        self._token_loaded = False
        self._queue = None
        self._task = None
        self._accepting = False
        self._logged = set()

    @property
    def enabled(self):
        return self._accepting

    @property
    def worker(self):
        return self._task

    def _log_once(self, kind, message, *args):
        if kind in self._logged:
            return
        self._logged.add(kind)
        self._logger.warning(message, *args)

    def _load_token(self):
        if self._token_loaded:
            return self._token
        self._token_loaded = True
        try:
            with open(self.token_file) as f:
                self._token = f.read().strip()
        except (OSError, TypeError):
            self._token = None
        if not self._token:
            self._log_once("token-missing", "response hook token-missing: %s", self.token_file)
        return self._token

    def start(self):
        if self._task:
            return True
        if not self.program_id or not self.url:
            return False
        if not self._load_token():
            return False
        self._queue = asyncio.Queue(maxsize=self.queue_size)
        self._accepting = True
        self._task = asyncio.create_task(self._run())
        return True

    def accepts(self, response):
        return _resource_type(response) in _RESOURCE_TYPES

    def prepare_body(self):
        """Decline and count an eligible response before a costly body read."""
        if not self._accepting:
            return False
        if self._queue.full():
            self.dropped += 1
            return False
        return True

    def observe(self, response, body=_MISSING):
        if not self._accepting or not self.accepts(response):
            return False
        value = _body(response) if body is _MISSING else body
        if callable(value) or not isinstance(value, (bytes, str)) or not self.prepare_body():
            return False
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        value, _ = _utf8_prefix(value, BODY_MAX)
        status = getattr(response, "status", None)
        status = int(status) if status is not None else None
        try:
            self._queue.put_nowait((value, status))
        except asyncio.QueueFull:
            self.dropped += 1
            return False
        return True

    async def observe_response(self, response):
        if not self._accepting or not self.accepts(response) or not self.prepare_body():
            return False
        body = response.body()
        if asyncio.iscoroutine(body):
            body = await body
        return self.observe(response, body)

    async def _post(self, client, body, status):
        data = serialize(self.program_id, body, status)
        if data is None:
            self._log_once("worker-exception", "response hook worker-exception: request too large")
            return
        headers = {
            "Content-Type": "application/json",
            "X-TelOS-Response-Token": self._token,
        }
        async with client.post(self.url, data=data, headers=headers) as response:
            response.release()
            if 200 <= response.status < 300:
                return
            if response.status == 401:
                self._log_once("401", "response hook 401: bad token")
            elif response.status == 403:
                self._log_once("403", "response hook 403: program not approved/active")
            else:
                self._log_once("http-error", "response hook http-error: status=%d", response.status)

    async def _run(self):
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as client:
            while True:
                body, status = await self._queue.get()
                try:
                    try:
                        await self._post(client, body, status)
                    except Exception as exc:
                        self._log_once(
                            "worker-exception",
                            "response hook worker-exception: %s",
                            type(exc).__name__,
                        )
                    if self.dropped and "enqueue-drop" not in self._logged:
                        self._logged.add("enqueue-drop")
                        await asyncio.to_thread(
                            self._logger.warning, "response hook enqueue-drop: dropped=%d", self.dropped,
                        )
                finally:
                    self._queue.task_done()

    async def stop(self, *, drain_timeout=0.25):
        self._accepting = False
        task = self._task
        if not task:
            return
        try:
            await asyncio.wait_for(self._queue.join(), drain_timeout)
        except asyncio.TimeoutError:
            pass
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._log_once(
                "worker-exception",
                "response hook worker-exception: %s",
                type(exc).__name__,
            )
        self._task = None


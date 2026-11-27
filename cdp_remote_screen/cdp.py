"""Chrome DevTools Protocol over one browser-level WebSocket: commands with answers, events to handlers, tabs as
flat sessions (Target.attachToTarget with flatten)."""

from __future__ import annotations

import http.client
import json
import logging
import threading
from collections import defaultdict
from collections.abc import Callable
from urllib.parse import urlsplit

from .ws import WebSocket, WebSocketError, connect

log = logging.getLogger(__name__)


class CDPError(RuntimeError):
    """The browser answered with an error or the connection is gone."""


def browser_url(endpoint: str, timeout: float = 5) -> str:
    """The browser's WebSocket address from http://host:port/json/version."""
    parts = urlsplit(endpoint)
    if parts.scheme == "ws":
        return endpoint
    if parts.scheme != "http" or not parts.hostname:
        raise CDPError(f"expected http://host:port or ws://..., got {endpoint}")
    conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)
    conn.sock = connect(parts.hostname, parts.port or 80, timeout)
    try:
        conn.request("GET", "/json/version", headers={"Host": f"{parts.hostname}:{parts.port or 80}"})
        answer = conn.getresponse()
        data = json.loads(answer.read())
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise CDPError(f"no DevTools endpoint at {endpoint} ({type(exc).__name__})") from None
    finally:
        conn.close()
    if "webSocketDebuggerUrl" not in data:
        raise CDPError(f"no DevTools endpoint at {endpoint}")
    return data["webSocketDebuggerUrl"]


class Connection:
    """One WebSocket to the browser. A reader thread hands answers to the waiting caller and events to handlers;
    handlers run in that thread and must be quick."""

    def __init__(self, url: str, timeout: float = 10) -> None:
        self.ws = WebSocket(url, timeout)
        self.alive = True
        self._next = 0
        self._lock = threading.Lock()
        self._waiting: dict[int, list] = {}
        self._handlers: dict[str, list[Callable[[dict, str | None], None]]] = defaultdict(list)
        self._reader = threading.Thread(target=self._read, name="cdp-reader", daemon=True)
        self._reader.start()

    def on(self, method: str, handler: Callable[[dict, str | None], None]) -> None:
        self._handlers[method].append(handler)

    def send(self, method: str, params: dict | None = None, session: str | None = None, timeout: float = 30) -> dict:
        if not self.alive:
            raise CDPError("the browser connection is closed")
        slot: list = [threading.Event(), None]
        with self._lock:
            self._next += 1
            mid = self._next
            self._waiting[mid] = slot
        message = {"id": mid, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        try:
            self.ws.send(json.dumps(message))
        except OSError:
            self._waiting.pop(mid, None)
            self.alive = False
            raise CDPError("the browser connection is closed") from None
        if not slot[0].wait(timeout):
            self._waiting.pop(mid, None)
            raise CDPError(f"{method}: no answer within {timeout:g} s")
        answer = slot[1]
        if answer is None:
            raise CDPError("the browser connection is closed")
        if "error" in answer:
            raise CDPError(f"{method}: {answer['error'].get('message', 'error')}")
        return answer.get("result") or {}

    def _read(self) -> None:
        try:
            while True:
                message = json.loads(self.ws.recv())
                if "id" in message:
                    slot = self._waiting.pop(message["id"], None)
                    if slot is not None:
                        slot[1] = message
                        slot[0].set()
                    continue
                for handler in list(self._handlers.get(message.get("method", ""), ())):
                    try:
                        handler(message.get("params") or {}, message.get("sessionId"))
                    except Exception:  # one bad handler must not stop the reader
                        log.exception("handler for %s failed", message.get("method"))
        except (WebSocketError, OSError, ValueError):
            pass
        finally:
            self.alive = False
            for slot in list(self._waiting.values()):
                slot[0].set()
            self._waiting.clear()

    def close(self) -> None:
        self.alive = False
        self.ws.close()


def open_connection(endpoint: str) -> Connection:
    return Connection(browser_url(endpoint))

"""The remote control: one browser tab at a time, a live picture while someone watches, and the few inputs a
phone or a mouse can give.

Pictures. On a desktop the browser sends a screencast; each frame is acknowledged at most every 0.1 s, so the
source never delivers more than ten frames per second (an animated page sends a lot otherwise). A page that does
not repaint sends no frames, so after 1.5 s of silence the controller takes a still itself, then at most every 4 s.
On a phone the page is drawn at the phone's width and pixel density instead (device metrics override), so sites show
their mobile layout, sharp enough to zoom. The screencast only delivers single density there, so the phone gets
stills, at most five per second and only when something changed.

Inputs. Positions arrive as fractions of the picture and become CSS pixels of the page. Text is inserted as typed
and never logged, because it is often a password. Keys are limited to editing and navigation keys plus the
clipboard and undo shortcuts; nothing that acts on the browser itself (new tab, developer tools, print). Addresses
must be http or https.

Watching never opens a tab. A tab that appears while someone works (a sign-in popup) becomes the controlled one;
when it closes, the newest remaining tab takes over."""

from __future__ import annotations

import base64
import logging
import re
import threading
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from .cdp import CDPError, Connection, open_connection

log = logging.getLogger(__name__)

ACTIONS = ("click", "down", "move", "up", "wheel", "type", "key", "goto", "back", "forward", "reload", "tab",
           "close_tab", "view")
KEYS = {  # key, code, Windows virtual key code, text
    "Enter": ("Enter", "Enter", 13, "\r"), "Tab": ("Tab", "Tab", 9, ""), "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""), "Escape": ("Escape", "Escape", 27, ""),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""), "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""), "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Home": ("Home", "Home", 36, ""), "End": ("End", "End", 35, ""), "PageUp": ("PageUp", "PageUp", 33, ""),
    "PageDown": ("PageDown", "PageDown", 34, ""), "Space": (" ", "Space", 32, " "),
}
KEY = re.compile(r"^(?:(?:Shift\+)?(?:" + "|".join(sorted(KEYS)) + r")|(?:Control|Meta)\+(?:[acvxyz]|Shift\+z))$")
MODIFIERS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
TEXT_MAX = 2000
WHEEL_MAX = 3000
WATCH_S = 6  # someone watches while the stream asked for a picture within this time
STATE_S = 0.5
QUIET_S, STILL_S = 1.5, 4.0
ACK_S = 0.1
PHONE_FRAME_S = 0.2
VIEW_WIDTH, VIEW_HEIGHT, VIEW_DPR = (280, 1366), (400, 2000), (1.0, 3.0)
MIN_WINDOW, POPUP = (400, 300), {"width": 720, "height": 820}
SCREENCAST = {"format": "jpeg", "quality": 62, "maxWidth": 1920, "maxHeight": 1920}


class RemoteError(RuntimeError):
    """The action did not work. Never contains typed text."""


class Frames:
    """The newest picture for any number of viewers."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self.image: bytes | None = None
        self.meta: dict = {}
        self.number = 0
        self._seen = 0.0

    def watched(self) -> bool:
        return time.monotonic() - self._seen < WATCH_S

    def publish(self, image: bytes, meta: dict) -> None:
        with self._cond:
            self.image, self.meta, self.number = image, meta, self.number + 1
            self._cond.notify_all()

    def wait(self, after: int, timeout: float) -> tuple[bytes | None, int]:
        """The next picture after number `after`, or the current one after `timeout`. Counts as watching."""
        self._seen = time.monotonic()
        with self._cond:
            self._cond.wait_for(lambda: self.number != after, timeout=timeout)
            return self.image, self.number


def check_url(raw) -> str:
    """Web addresses only; without a scheme it becomes https. javascript:, file:, chrome: and the like never."""
    url = str(raw or "").strip()
    if not url:
        raise RemoteError("address missing")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        if re.match(r"^[a-z][a-z0-9+.-]*:", url, re.IGNORECASE) and not re.match(r"^[\w.-]+:\d+", url):
            raise RemoteError("only web addresses")
        url = f"https://{url}"
    if not urlsplit(url).hostname:
        raise RemoteError("not a valid address")
    return url


def check_view(data: dict) -> dict | None:
    if data.get("off"):
        return None
    try:
        width, height, dpr = int(float(data["width"])), int(float(data["height"])), float(data["dpr"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise RemoteError("size missing") from None
    return {"width": max(VIEW_WIDTH[0], min(VIEW_WIDTH[1], width)),
            "height": max(VIEW_HEIGHT[0], min(VIEW_HEIGHT[1], height)),
            "dpr": round(max(VIEW_DPR[0], min(VIEW_DPR[1], dpr)), 1)}


def key_event(name: str) -> dict:
    """Parameters for Input.dispatchKeyEvent from a name like "Shift+Tab" or "Control+a"."""
    if not KEY.match(name):
        raise RemoteError("key not allowed")
    *mods, key = name.split("+")
    modifiers = sum(MODIFIERS[m] for m in mods)
    if key in KEYS:
        key_, code, vk, text = KEYS[key]
    else:  # a letter of a shortcut
        key_, code, vk, text = key, f"Key{key.upper()}", ord(key.upper()), ""
    event = {"key": key_, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
             "modifiers": modifiers}
    if text and not modifiers & (MODIFIERS["Control"] | MODIFIERS["Meta"]):
        event["text"] = event["unmodifiedText"] = text
    return event


def _clamp(value, limit: int) -> int:
    try:
        return max(-limit, min(limit, int(float(value or 0))))
    except (TypeError, ValueError, OverflowError):
        return 0


class Remote:
    def __init__(self, endpoint: str, connect: Callable[[str], Connection] = open_connection) -> None:
        self.endpoint = endpoint
        self._open = connect
        self.frames = Frames()
        self.state: dict = {"browser": "off"}
        self.view: dict | None = None
        self._lock = threading.RLock()  # actions and the picture pump take turns
        self._targets_lock = threading.Lock()
        self._conn: Connection | None = None
        self._targets: dict[str, dict] = {}  # open tabs in the order they appeared
        self._ready = False  # after the first list of tabs: a new tab from now on is a popup to follow
        self._follow: str | None = None
        self._active: str | None = None
        self._attached: str | None = None
        self._session: str | None = None
        self._casting = False
        self._pressed = False
        self._acks: list[int] = []
        self._frame_time = self._still_time = self._ack_time = self._state_time = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="picture-pump", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self._conn is not None:
                try:
                    self._stop_pictures()
                except CDPError:
                    pass
                self._conn.close()

    def _reset(self) -> None:
        with self._targets_lock:
            self._targets.clear()
        self._conn, self._ready, self._follow = None, False, None
        self._active = self._attached = self._session = None
        self._casting = self._pressed = False
        self._acks.clear()

    def _connection(self) -> Connection:
        if self._conn is not None and self._conn.alive:
            return self._conn
        self._reset()
        try:
            conn = self._open(self.endpoint)
        except (CDPError, OSError) as exc:
            self.state = {"browser": "off"}
            raise RemoteError(f"browser not reachable at {self.endpoint}") from exc
        conn.on("Target.targetCreated", self._target_seen)
        conn.on("Target.targetInfoChanged", self._target_seen)
        conn.on("Target.targetDestroyed", self._target_gone)
        conn.on("Page.screencastFrame", self._screencast_frame)
        self._conn = conn
        conn.send("Target.setDiscoverTargets", {"discover": True})
        for info in conn.send("Target.getTargets").get("targetInfos", []):
            self._target_seen({"targetInfo": info}, None)
        self._ready = True
        return conn

    # ------------------------------------------------------------------ events (reader thread)

    def _target_seen(self, params: dict, _session: str | None) -> None:
        info = params.get("targetInfo") or {}
        if info.get("type") != "page":
            return
        tid = info["targetId"]
        with self._targets_lock:
            new = tid not in self._targets
            self._targets[tid] = {"title": info.get("title", ""), "url": info.get("url", "")}
            if new and self._ready:
                self._follow = tid

    def _target_gone(self, params: dict, _session: str | None) -> None:
        with self._targets_lock:
            self._targets.pop(params.get("targetId", ""), None)
            if params.get("targetId") == self._attached:  # its session is gone with it
                self._attached = self._session = None
                self._casting = False

    def _screencast_frame(self, params: dict, session: str | None) -> None:
        if session != self._session:
            return
        self.frames.publish(base64.b64decode(params["data"]), params.get("metadata") or {})
        self._acks.append(params["sessionId"])
        self._frame_time = time.monotonic()

    # ------------------------------------------------------------------ the controlled tab

    def _tab(self, create: bool) -> str | None:
        """The session of the controlled tab. A new tab is only made for an action, never for watching."""
        conn = self._connection()
        with self._targets_lock:
            if self._follow in self._targets:
                self._active = self._follow
            self._follow = None
            if self._active not in self._targets:
                self._active = next(reversed(self._targets), None)
        if self._active is None:
            if not create:
                return None
            tid = conn.send("Target.createTarget", {"url": "about:blank"})["targetId"]
            with self._targets_lock:
                self._targets.setdefault(tid, {"title": "", "url": "about:blank"})
            self._active = tid
        if self._attached != self._active:
            self._attach(conn, self._active)
        return self._session

    def _attach(self, conn: Connection, tid: str) -> None:
        self._stop_pictures()
        if self._session:
            try:
                conn.send("Target.detachFromTarget", {"sessionId": self._session})
            except CDPError:
                pass
        session = conn.send("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
        conn.send("Target.activateTarget", {"targetId": tid})
        conn.send("Page.enable", session=session)
        self._fit_window(conn, tid)
        self._session, self._attached = session, tid
        self._frame_time = self._still_time = 0.0  # a new tab gets a picture right away, even if it is quiet

    def _fit_window(self, conn: Connection, tid: str) -> None:
        """Without a screen, popups (a sign-in window) open tiny; give them the size of a normal sign-in window."""
        try:
            window = conn.send("Browser.getWindowForTarget", {"targetId": tid})
            bounds = window.get("bounds") or {}
            if (bounds.get("width") or 0) < MIN_WINDOW[0] or (bounds.get("height") or 0) < MIN_WINDOW[1]:
                conn.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": POPUP})
        except (CDPError, KeyError):
            pass  # a browser without window management

    # ------------------------------------------------------------------ pictures

    def _start_pictures(self) -> None:
        conn, session = self._conn, self._session
        if conn is None or session is None:
            return
        if self.view:
            conn.send("Emulation.setDeviceMetricsOverride", {
                "width": self.view["width"], "height": self.view["height"],
                "deviceScaleFactor": self.view["dpr"], "mobile": False}, session=session)
            self._still_time = 0.0
        else:
            conn.send("Page.startScreencast", SCREENCAST, session=session)
        self._casting = True

    def _stop_pictures(self) -> None:
        conn, session = self._conn, self._session
        if conn is not None and session is not None and self._casting and conn.alive:
            try:
                conn.send("Page.stopScreencast", session=session)
                conn.send("Emulation.clearDeviceMetricsOverride", session=session)
            except CDPError:  # the tab is already closed
                pass
        self._casting = False
        self._acks.clear()

    def _still(self) -> None:
        conn, session = self._conn, self._session
        if conn is None or session is None:
            return
        quality = 50 if self.view else 62  # on a phone every kilobyte counts
        data = base64.b64decode(conn.send("Page.captureScreenshot", {"format": "jpeg", "quality": quality},
                                          session=session)["data"])
        self._still_time = time.monotonic()
        if data == self.frames.image:
            return
        viewport = conn.send("Page.getLayoutMetrics", session=session).get("cssVisualViewport") or {}
        self.frames.publish(data, {"deviceWidth": viewport.get("clientWidth"),
                                   "deviceHeight": viewport.get("clientHeight")})

    def _loop(self) -> None:
        while not self._stop.is_set():
            watching = self.frames.watched()
            try:
                with self._lock:
                    self._tick(watching)
            except (RemoteError, CDPError, OSError, KeyError) as exc:
                log.debug("picture pump: %s", exc)
                time.sleep(1)
            self._stop.wait(0.02 if watching and self._casting else 0.5)

    def _tick(self, watching: bool) -> None:
        if not watching:
            if self._casting:
                self._stop_pictures()
            self.view = None  # the next viewer says how large its picture is
            return
        if self._tab(create=False) is None:
            self.state = {"browser": "on", "url": "", "title": "", "tabs": []}
            return
        if not self._casting:
            self._start_pictures()
        now = time.monotonic()
        if self._acks and now - self._ack_time >= ACK_S and self._conn is not None:
            self._ack_time = now
            while self._acks:
                self._conn.send("Page.screencastFrameAck", {"sessionId": self._acks.pop(0)}, session=self._session)
        phone_due = self.view and now - self._still_time >= PHONE_FRAME_S
        quiet_page = not self.view and now - self._frame_time >= QUIET_S and now - self._still_time >= STILL_S
        if phone_due or quiet_page:
            self._still()
        if now - self._state_time >= STATE_S:
            self._state_time = now
            self._refresh_tabs()
            self.state = self.describe()

    def _refresh_tabs(self) -> None:
        """Titles and addresses as they are now (the change events of the browser come late or not at all)."""
        if self._conn is None:
            return
        infos = [i for i in self._conn.send("Target.getTargets").get("targetInfos", []) if i.get("type") == "page"]
        with self._targets_lock:
            alive = {i["targetId"] for i in infos}
            for tid in [t for t in self._targets if t not in alive]:
                del self._targets[tid]
            for info in infos:
                if info["targetId"] not in self._targets and self._ready:
                    self._follow = info["targetId"]  # a tab that opened in the meantime, e.g. a sign-in popup
                self._targets[info["targetId"]] = {"title": info.get("title", ""), "url": info.get("url", "")}

    def describe(self) -> dict:
        with self._targets_lock:
            tabs = [{"i": i, "title": (t["title"] or t["url"])[:80], "active": tid == self._active}
                    for i, (tid, t) in enumerate(self._targets.items())]
            current = self._targets.get(self._active or "", {})
        return {"browser": "on", "url": current.get("url", ""), "title": current.get("title", "")[:80], "tabs": tabs}

    # ------------------------------------------------------------------ actions

    def do(self, action: str, data: dict) -> None:
        if action not in ACTIONS:
            raise RemoteError("unknown action")
        with self._lock:
            try:
                self._do(action, data)
            except CDPError as exc:
                if action == "type":  # the browser's message could quote the text
                    raise RemoteError("typing did not work") from None
                raise RemoteError(str(exc)[:200]) from None
            if self._conn is None:
                self.state = {"browser": "off"}
                return
            try:
                self._refresh_tabs()
            except CDPError:
                pass
            self.state = self.describe()

    def _do(self, action: str, data: dict) -> None:
        conn = self._connection()
        if action == "view":
            self.view = check_view(data)
            if self._casting:
                self._stop_pictures()
                self._start_pictures()
            return
        if action in ("tab", "close_tab"):
            with self._targets_lock:
                ids = list(self._targets)
            try:
                tid = ids[int(str(data.get("i")))]
            except (ValueError, IndexError):
                raise RemoteError("no such tab") from None
            if action == "tab":
                self._active = tid
                self._tab(create=False)
            elif len(ids) < 2:
                raise RemoteError("the last tab stays open")
            else:
                conn.send("Target.closeTarget", {"targetId": tid})
            return
        session = self._tab(create=True)
        if action in ("click", "down", "move", "up"):
            x, y = self._point(data)
            if action == "move":
                conn.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y,
                                                       "button": "left" if self._pressed else "none",
                                                       "buttons": 1 if self._pressed else 0}, session=session)
                return
            conn.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, session=session)
            if action in ("click", "down"):
                conn.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left",
                                                       "buttons": 1, "clickCount": 1}, session=session)
                self._pressed = True
            if action in ("click", "up"):
                conn.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left",
                                                       "buttons": 0, "clickCount": 1}, session=session)
                self._pressed = False
        elif action == "wheel":
            x, y = self._point(data) if "x" in data else self._point({"x": 0.5, "y": 0.5})
            conn.send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y,
                                                   "deltaX": _clamp(data.get("dx"), WHEEL_MAX),
                                                   "deltaY": _clamp(data.get("dy"), WHEEL_MAX)}, session=session)
        elif action == "type":
            text = str(data.get("text", ""))[:TEXT_MAX]
            if text:
                conn.send("Input.insertText", {"text": text}, session=session)
        elif action == "key":
            event = key_event(str(data.get("key", "")))
            conn.send("Input.dispatchKeyEvent", {"type": "keyDown" if "text" in event else "rawKeyDown", **event},
                      session=session)
            conn.send("Input.dispatchKeyEvent", {"type": "keyUp", **{k: v for k, v in event.items()
                                                                     if k not in ("text", "unmodifiedText")}},
                      session=session)
        elif action == "goto":
            answer = conn.send("Page.navigate", {"url": check_url(data.get("url"))}, session=session)
            if answer.get("errorText"):
                raise RemoteError(answer["errorText"])
        elif action in ("back", "forward"):
            history = conn.send("Page.getNavigationHistory", session=session)
            target = history.get("currentIndex", 0) + (-1 if action == "back" else 1)
            entries = history.get("entries") or []
            if not 0 <= target < len(entries):
                raise RemoteError("nothing to go " + action)
            conn.send("Page.navigateToHistoryEntry", {"entryId": entries[target]["id"]}, session=session)
        elif action == "reload":
            conn.send("Page.reload", session=session)

    def _point(self, data: dict) -> tuple[float, float]:
        """A position given as fractions of the picture, in CSS pixels of the page."""
        try:
            fx, fy = float(data.get("x")), float(data.get("y"))
        except (TypeError, ValueError):
            raise RemoteError("position missing") from None
        if not (0 <= fx <= 1 and 0 <= fy <= 1):
            raise RemoteError("position outside the picture")
        width, height = self.frames.meta.get("deviceWidth"), self.frames.meta.get("deviceHeight")
        if not (width and height) and self._conn is not None:
            viewport = self._conn.send("Page.getLayoutMetrics", session=self._session).get("cssVisualViewport") or {}
            width, height = viewport.get("clientWidth"), viewport.get("clientHeight")
        if not (width and height):
            raise RemoteError("page size unknown")
        return round(fx * float(width), 1), round(fy * float(height), 1)

import pytest

from cdp_remote_screen.cdp import CDPError
from cdp_remote_screen.control import Remote, RemoteError, _clamp, check_url, check_view, key_event


class FakeConnection:
    """Records every command; answers from a table; can play browser events."""

    def __init__(self, tabs=("t1",)):
        self.alive = True
        self.sent = []
        self.handlers = {}
        self.tabs = list(tabs)
        self.history = {"currentIndex": 0, "entries": [{"id": 1}]}

    def on(self, method, handler):
        self.handlers.setdefault(method, []).append(handler)

    def emit(self, method, params):
        for handler in self.handlers.get(method, []):
            handler(params, None)

    def send(self, method, params=None, session=None, timeout=30):
        self.sent.append((method, params or {}, session))
        if method == "Target.getTargets":
            return {"targetInfos": [{"type": "page", "targetId": t, "title": t.upper(), "url": f"https://{t}.example"}
                                    for t in self.tabs]}
        if method == "Target.attachToTarget":
            return {"sessionId": "s-" + params["targetId"]}
        if method == "Target.createTarget":
            self.tabs.append("new")
            return {"targetId": "new"}
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"clientWidth": 1000, "clientHeight": 500}}
        if method == "Page.captureScreenshot":
            return {"data": "anBlZw=="}  # "jpeg"
        if method == "Page.getNavigationHistory":
            return self.history
        if method == "Input.insertText" and params["text"] == "boom":
            raise CDPError("Input.insertText: could not insert boom")
        return {}

    def calls(self, method):
        return [p for m, p, _ in self.sent if m == method]

    def close(self):
        self.alive = False


@pytest.fixture
def remote():
    conn = FakeConnection()
    r = Remote("ws://localhost:1/x", connect=lambda endpoint: conn)
    r.conn = conn
    return r


def test_addresses():
    assert check_url("example.org/a") == "https://example.org/a"
    assert check_url("localhost:8080") == "https://localhost:8080"
    assert check_url("http://example.org") == "http://example.org"
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "chrome://settings", "", "https://"):
        with pytest.raises(RemoteError):
            check_url(bad)


def test_view_sizes_are_clamped():
    assert check_view({"width": 10, "height": 99999, "dpr": 7}) == {"width": 280, "height": 2000, "dpr": 3.0}
    assert check_view({"off": 1}) is None
    with pytest.raises(RemoteError):
        check_view({"width": float("inf"), "height": 1, "dpr": 1})
    with pytest.raises(RemoteError):
        check_view({"width": "x"})


def test_keys():
    assert key_event("Enter")["text"] == "\r"
    shift_tab = key_event("Shift+Tab")
    assert (shift_tab["key"], shift_tab["modifiers"], "text" in shift_tab) == ("Tab", 8, False)
    select_all = key_event("Control+a")
    assert (select_all["code"], select_all["windowsVirtualKeyCode"], select_all["modifiers"]) == ("KeyA", 65, 2)
    assert key_event("Space")["text"] == " "
    assert key_event("Control+Shift+z")["modifiers"] == 10  # redo
    for bad in ("Control+t", "Control+Shift+i", "Control+Shift+c", "F12", "Alt+F4", "Meta+w", "a"):
        with pytest.raises(RemoteError):
            key_event(bad)


def test_click_lands_on_css_pixels_of_the_picture(remote):
    remote.frames.publish(b"jpeg", {"deviceWidth": 390, "deviceHeight": 700})
    remote.do("click", {"x": 0.5, "y": 0.25})
    events = remote.conn.calls("Input.dispatchMouseEvent")
    assert [(e["type"], e["x"], e["y"]) for e in events] == [
        ("mouseMoved", 195.0, 175.0), ("mousePressed", 195.0, 175.0), ("mouseReleased", 195.0, 175.0)]
    with pytest.raises(RemoteError, match="outside"):
        remote.do("click", {"x": 1.5, "y": 0})


def test_hold_and_drag_keep_the_button_down(remote):
    remote.do("down", {"x": 0.1, "y": 0.1})
    remote.do("move", {"x": 0.2, "y": 0.1})
    remote.do("up", {"x": 0.2, "y": 0.1})
    kinds = [(e["type"], e.get("buttons")) for e in remote.conn.calls("Input.dispatchMouseEvent")]
    assert kinds == [("mouseMoved", None), ("mousePressed", 1), ("mouseMoved", 1), ("mouseMoved", None),
                     ("mouseReleased", 0)]


def test_wheel_text_and_keys(remote):
    remote.do("wheel", {"dy": 99999, "dx": "x"})
    wheel = remote.conn.calls("Input.dispatchMouseEvent")[-1]
    assert (wheel["deltaY"], wheel["deltaX"], wheel["x"]) == (3000, 0, 500.0)
    assert _clamp(float("inf"), 3000) == 0 and _clamp(-5000, 3000) == -3000
    remote.do("type", {"text": "y" * 5000})
    assert len(remote.conn.calls("Input.insertText")[-1]["text"]) == 2000
    with pytest.raises(RemoteError) as err:
        remote.do("type", {"text": "boom"})
    assert "boom" not in str(err.value)  # typed text never shows up in a message
    remote.do("key", {"key": "Enter"})
    assert [e["type"] for e in remote.conn.calls("Input.dispatchKeyEvent")] == ["keyDown", "keyUp"]


def test_navigation(remote):
    remote.do("goto", {"url": "example.org"})
    assert remote.conn.calls("Page.navigate") == [{"url": "https://example.org"}]
    with pytest.raises(RemoteError, match="nothing to go back"):
        remote.do("back", {})
    remote.conn.history = {"currentIndex": 1, "entries": [{"id": 7}, {"id": 8}]}
    remote.do("back", {})
    assert remote.conn.calls("Page.navigateToHistoryEntry") == [{"entryId": 7}]


def test_watching_never_opens_a_tab_but_an_action_does(remote):
    remote.conn.tabs = []
    remote._tick(watching=True)
    assert remote.state == {"browser": "on", "url": "", "title": "", "tabs": []}
    assert not remote.conn.calls("Target.createTarget")
    remote.do("goto", {"url": "example.org"})
    assert remote.conn.calls("Target.createTarget") == [{"url": "about:blank"}]


def test_a_new_tab_is_followed_and_the_last_one_stays(remote):
    remote.do("reload", {})
    assert remote.describe()["title"] == "T1"
    remote.conn.tabs.append("t2")
    remote.conn.emit("Target.targetCreated", {"targetInfo": {"type": "page", "targetId": "t2", "title": "Sign in",
                                                               "url": "https://t2.example"}})
    remote.do("reload", {})
    assert remote.state["title"] == "T2" and [t["active"] for t in remote.state["tabs"]] == [False, True]
    remote.do("close_tab", {"i": 1})
    remote.conn.tabs.remove("t2")
    remote.conn.emit("Target.targetDestroyed", {"targetId": "t2"})
    remote.do("reload", {})
    assert remote.state["title"] == "T1"
    with pytest.raises(RemoteError, match="last tab"):
        remote.do("close_tab", {"i": 0})


def test_phone_view_uses_device_metrics_instead_of_the_screencast(remote):
    remote.do("view", {"width": 390, "height": 700, "dpr": 3})
    remote._tick(watching=True)
    override = remote.conn.calls("Emulation.setDeviceMetricsOverride")
    assert override == [{"width": 390, "height": 700, "deviceScaleFactor": 3.0, "mobile": False}]
    assert not remote.conn.calls("Page.startScreencast")
    remote.do("view", {"off": 1})
    assert remote.conn.calls("Page.startScreencast")


def test_unknown_action(remote):
    with pytest.raises(RemoteError):
        remote.do("evaluate", {"js": "1"})

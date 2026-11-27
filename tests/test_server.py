import http.client
import json
import threading

import pytest

from cdp_remote_screen.control import Frames, RemoteError
from cdp_remote_screen.server import Server, load_token


class FakeRemote:
    def __init__(self):
        self.frames = Frames()
        self.state = {"browser": "on", "url": "https://example.org/", "title": "Example", "tabs": []}
        self.done = []

    def do(self, action, data):
        if action == "goto" and data.get("url") == "javascript:x":
            raise RemoteError("only web addresses")
        self.done.append((action, data))


@pytest.fixture
def server(tmp_path):
    remote = FakeRemote()
    srv = Server(("localhost", 0), remote, load_token(tmp_path / "token"))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def call(srv, method, path, body=None, token=None, host="localhost"):
    conn = http.client.HTTPConnection("localhost", srv.server_address[1], timeout=10)
    headers = {"Host": host} | ({"X-Token": token} if token else {})
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp, data


def test_token_is_kept_private_and_stable(tmp_path):
    first = load_token(tmp_path / "t")
    assert load_token(tmp_path / "t") == first and len(first) >= 32
    assert (tmp_path / "t").stat().st_mode & 0o777 == 0o600


def test_page_is_served_with_a_strict_policy(server):
    resp, page = call(server, "GET", "/")
    assert resp.status == 200 and b'<img id="picture"' in page
    assert "script-src 'self'" in resp.getheader("Content-Security-Policy")
    assert resp.getheader("X-Frame-Options") == "DENY"
    assert call(server, "GET", "/app.js")[0].status == 200


def test_foreign_host_and_missing_token_are_refused(server):
    assert call(server, "GET", "/", host="attacker.example")[0].status == 403
    assert call(server, "GET", "/state")[0].status == 403
    assert call(server, "GET", "/state", token="wrong")[0].status == 403
    assert call(server, "POST", "/do", json.dumps({"action": "reload"}))[0].status == 403
    assert call(server, "GET", "/frame", token="wrong")[0].status == 403
    assert server.remote.done == []


def test_state_and_actions(server):
    _, data = call(server, "GET", "/state", token=server.token)
    assert json.loads(data)["title"] == "Example"
    _, data = call(server, "POST", "/do", json.dumps({"action": "click", "x": 0.5, "y": 0.5}), server.token)
    assert json.loads(data) == {"ok": True} and server.remote.done == [("click", {"x": 0.5, "y": 0.5})]
    _, data = call(server, "POST", "/do", json.dumps({"action": "goto", "url": "javascript:x"}), server.token)
    assert json.loads(data) == {"ok": False, "error": "only web addresses"}
    assert call(server, "POST", "/do", "not json", server.token)[0].status == 400
    assert call(server, "POST", "/do", "[1]", server.token)[0].status == 400


def test_pictures_come_one_at_a_time(server, monkeypatch):
    monkeypatch.setattr("cdp_remote_screen.server.FRAME_WAIT_S", 0.2)
    assert call(server, "GET", "/frame?after=-1")[0].status == 403
    resp, _ = call(server, "GET", "/frame?after=-1", token=server.token)
    assert resp.status == 204  # no picture yet
    server.remote.frames.publish(b"\xff\xd8 first \xff\xd9", {})
    resp, data = call(server, "GET", "/frame?after=-1", token=server.token)
    assert (resp.status, resp.getheader("Content-Type"), data) == (200, "image/jpeg", b"\xff\xd8 first \xff\xd9")
    number = resp.getheader("X-Frame")
    assert call(server, "GET", f"/frame?after={number}", token=server.token)[0].status == 204  # nothing new
    server.remote.frames.publish(b"\xff\xd8 second \xff\xd9", {})
    resp, data = call(server, "GET", f"/frame?after={number}", token=server.token)
    assert resp.status == 200 and b"second" in data

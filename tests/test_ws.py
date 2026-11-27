import base64
import hashlib
import socket
import struct
import threading

import pytest

from cdp_remote_screen.ws import GUID, WebSocket, WebSocketError


def serve_once(script):
    """A one-connection WebSocket server on loopback; `script(conn)` talks to the client after the handshake."""
    listener = socket.create_server(("localhost", 0))
    port = listener.getsockname()[1]
    result = {}

    def run():
        conn, _ = listener.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            key = next(line.split(b":", 1)[1].strip() for line in data.split(b"\r\n")
                       if line.lower().startswith(b"sec-websocket-key"))
            accept = base64.b64encode(hashlib.sha1(key + GUID.encode()).digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            try:
                result["value"] = script(conn)
            except (OSError, AssertionError) as exc:  # reported to the test
                result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return f"ws://localhost:{port}/devtools/browser/x", thread, result, listener


def read_frame(conn):
    def exact(n):
        out = b""
        while len(out) < n:
            out += conn.recv(n - len(out))
        return out
    b1, b2 = exact(2)
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack("!H", exact(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", exact(8))[0]
    assert b2 & 0x80, "client frames must be masked"
    mask = exact(4)
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(exact(n)))
    return b1 & 0x0F, payload


def frame(opcode, payload, fin=True):
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 1 << 16:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


@pytest.mark.parametrize("size", [5, 300, 70000])
def test_messages_of_every_length_class_round_trip(size):
    def echo(conn):
        opcode, payload = read_frame(conn)
        conn.sendall(frame(opcode, payload))
        return payload

    url, thread, result, listener = serve_once(echo)
    ws = WebSocket(url)
    text = "x" * (size - 1) + "é"
    ws.send(text)
    assert ws.recv() == text
    thread.join(5)
    assert result["value"].decode() == text
    ws.close()
    listener.close()


def test_ping_is_answered_and_fragments_are_joined():
    def script(conn):
        conn.sendall(frame(0x9, b"hi"))  # ping
        conn.sendall(frame(0x1, b'{"a":', fin=False) + frame(0x0, b" 1}"))
        return read_frame(conn)

    url, thread, result, listener = serve_once(script)
    ws = WebSocket(url)
    assert ws.recv() == '{"a": 1}'
    thread.join(5)
    assert result["value"] == (0xA, b"hi")
    ws.close()
    listener.close()


def test_close_from_the_other_side_ends_recv():
    url, _, _, listener = serve_once(lambda conn: conn.sendall(frame(0x8, struct.pack("!H", 1000))))
    ws = WebSocket(url)
    with pytest.raises(WebSocketError):
        ws.recv()
    ws.close()
    listener.close()


def test_a_frame_larger_than_the_limit_is_refused_before_reading(monkeypatch):
    monkeypatch.setattr("cdp_remote_screen.ws.MAX_MESSAGE", 1000)
    url, _, _, listener = serve_once(lambda conn: conn.sendall(b"\x81\x7f" + struct.pack("!Q", 2**40)))
    ws = WebSocket(url)
    with pytest.raises(WebSocketError, match="too large"):
        ws.recv()
    ws.close()
    listener.close()


def test_only_ws_addresses():
    with pytest.raises(WebSocketError):
        WebSocket("http://localhost:9222/")

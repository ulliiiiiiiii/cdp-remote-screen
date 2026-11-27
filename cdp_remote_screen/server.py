"""The web side: one page, the newest picture, the state of the tabs, and actions.

Who may connect: loopback, plus the networks given with --allow. The Host header has to name this server (against
DNS rebinding). Every call except the page itself needs the token in the header X-Token. The token lives in the
address fragment of the link printed at start, so it is never part of a request line.

Pictures go one at a time: the page asks for the next one only after it has shown the current one. On a slow phone
connection old pictures never pile up, and every browser shows them (multipart streams are not updated reliably
by all of them)."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs

from .control import Remote, RemoteError

log = logging.getLogger(__name__)

STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
FRAME_WAIT_S = 10.0  # how long a picture request waits for something new before it answers 204
BODY_MAX = 16 * 1024


def load_token(path: Path) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
        if len(value) >= 32:
            return value
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(32)
    path.unlink(missing_ok=True)  # a new file, so it gets mode 600 even if the old one had another
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value)
    return value


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], remote: Remote, token: str, allow: Sequence[str] = (),
                 hostnames: Sequence[str] = ()) -> None:
        super().__init__(address, Handler)
        self.remote = remote
        self.token = token
        self.networks = [ipaddress.ip_network(n, strict=False) for n in allow]
        self.hostnames = {"localhost", address[0].lower(), *(h.lower() for h in hostnames)}

    def allowed(self, client: str, host_header: str | None) -> bool:
        try:
            ip = ipaddress.ip_address(client.split("%")[0])
        except ValueError:
            return False
        if not (ip.is_loopback or any(ip in net for net in self.networks)):
            return False
        host = (host_header or "").strip().lower()
        name = host[1:].split("]")[0] if host.startswith("[") else host.rsplit(":", 1)[0]
        if name in self.hostnames:
            return True
        try:
            return ipaddress.ip_address(name).is_loopback
        except ValueError:
            return False


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = "cdp-remote-screen"
    sys_version = ""
    timeout = 30  # a client that sends nothing does not keep a thread forever

    def log_message(self, format: str, *args) -> None:  # signature of BaseHTTPRequestHandler
        log.debug(re.sub(r"token=[^&\s\"]*", "token=...", format % args))  # the token never goes into a log

    def _headers(self, code: int, ctype: str, length: int | None = None, extra: dict | None = None) -> None:
        self.send_response(code)
        values = {"Content-Type": ctype, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                  "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY", "Content-Security-Policy": CSP}
        if length is not None:
            values["Content-Length"] = str(length)
        for name, value in (values | (extra or {})).items():
            self.send_header(name, value)
        self.end_headers()

    def _json(self, body: dict, code: int = 200) -> None:
        data = json.dumps(body).encode()
        self._headers(code, "application/json", len(data))
        self.wfile.write(data)

    def _token_ok(self, value: str | None) -> bool:
        return secrets.compare_digest((value or "").encode(), self.server.token.encode())

    def do_GET(self) -> None:
        if not self.server.allowed(self.client_address[0], self.headers.get("Host")):
            self.send_error(403)
            return
        path, _, query = self.path.partition("?")
        if path in STATIC:
            name, ctype = STATIC[path]
            data = resources.files("cdp_remote_screen").joinpath("static", name).read_bytes()
            self._headers(200, ctype, len(data))
            self.wfile.write(data)
        elif path == "/state":
            if not self._token_ok(self.headers.get("X-Token")):
                self.send_error(403)
                return
            self.server.remote.frames.wait(-1, 0)  # asking for the state counts as watching
            self._json(self.server.remote.state)
        elif path == "/frame":
            if not self._token_ok(self.headers.get("X-Token")):
                self.send_error(403)
                return
            try:
                after = int(parse_qs(query).get("after", ["-1"])[0])
            except ValueError:
                after = -1
            self._frame(after)
        else:
            self.send_error(404)

    def _frame(self, after: int) -> None:
        """The newest picture once it is newer than number `after`; 204 if nothing new came within FRAME_WAIT_S."""
        image, number = self.server.remote.frames.wait(after, timeout=FRAME_WAIT_S)
        if image is None or number == after:
            self._headers(204, "image/jpeg", 0)
            return
        self._headers(200, "image/jpeg", len(image), {"X-Frame": str(number)})
        self.wfile.write(image)

    def do_POST(self) -> None:
        if not self.server.allowed(self.client_address[0], self.headers.get("Host")):
            self.send_error(403)
            return
        if self.path != "/do" or not self._token_ok(self.headers.get("X-Token")):
            self.send_error(403 if self.path == "/do" else 404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if 0 < length <= BODY_MAX else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self.send_error(400)
            return
        action = str(body.pop("action", ""))
        try:
            self.server.remote.do(action, body)
        except RemoteError as exc:
            self._json({"ok": False, "error": str(exc)})
            return
        self._json({"ok": True})

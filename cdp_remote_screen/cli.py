"""Command line: attach to a running browser (--cdp) or start one (--launch), then serve the remote page."""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .control import Remote
from .server import Server, load_token

log = logging.getLogger(__name__)


def launch(binary: str, profile: Path, timeout: float = 30) -> tuple[subprocess.Popen, str]:
    """Start a Chromium-based browser with its own profile and a DevTools port chosen by the browser. On Linux it
    runs as a normal browser without a window (Ozone headless), which sites do not tell apart from a desktop
    browser; elsewhere in Chrome's headless mode. Returns the process and the DevTools WebSocket address."""
    path = shutil.which(binary) or binary
    profile.mkdir(parents=True, exist_ok=True)
    port_file = profile / "DevToolsActivePort"
    port_file.unlink(missing_ok=True)
    args = [path, f"--user-data-dir={profile}", "--remote-debugging-port=0", "--no-first-run",
            "--no-default-browser-check", "--window-size=1366,900"]
    args += ["--ozone-platform=headless"] if sys.platform.startswith("linux") else ["--headless=new"]
    process = subprocess.Popen([*args, "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        lines = port_file.read_text().split() if port_file.exists() else []
        if len(lines) >= 2:
            return process, f"ws://localhost:{lines[0]}{lines[1]}"
        if process.poll() is not None:
            raise SystemExit(f"cdp-remote-screen: {binary} exited with code {process.returncode}")
        time.sleep(0.2)
    stop_browser(process)
    raise SystemExit(f"cdp-remote-screen: {binary} opened no DevTools port within {timeout:g} s")


def stop_browser(process: subprocess.Popen) -> None:
    """Stop the browser with everything it started. Many browser commands are wrapper scripts that do not pass a
    signal on, so the whole process group gets it (the browser runs in its own session)."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        process.wait(10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _interrupt(_signum, _frame) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    parser = argparse.ArgumentParser(prog="cdp-remote-screen", description=(
        "Use a Chromium-based browser on this machine from your phone: live picture over the Chrome DevTools "
        "Protocol, taps, swipes, typing, address bar and tabs."))
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--cdp", default="http://localhost:9222",
                        help="DevTools endpoint of a running browser (default: %(default)s)")
    source.add_argument("--launch", metavar="BROWSER",
                        help="start this browser (e.g. chromium, google-chrome, brave-browser) with its own profile")
    parser.add_argument("--profile", type=Path, default=Path(state) / "cdp-remote-screen" / "profile",
                        help="profile folder for --launch; sign-ins stay there (default: %(default)s)")
    parser.add_argument("--host", default="localhost", help="address to listen on (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--allow", action="append", default=[], metavar="CIDR",
                        help="client network allowed besides loopback, e.g. your LAN or VPN; repeatable")
    parser.add_argument("--hostname", action="append", default=[], metavar="NAME",
                        help="another name you use in the browser for this machine; repeatable")
    parser.add_argument("--state-dir", type=Path, default=Path(state) / "cdp-remote-screen",
                        help="where the access token is kept (default: %(default)s)")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")

    process = None
    endpoint = args.cdp
    if args.launch:
        process, endpoint = launch(args.launch, args.profile)
    remote = Remote(endpoint)
    try:
        server = Server((args.host, args.port), remote, load_token(args.state_dir / "token"), args.allow,
                        args.hostname)
    except (OSError, ValueError) as exc:
        if process is not None:
            stop_browser(process)
        print(f"cdp-remote-screen: {exc}", file=sys.stderr)
        return 1
    remote.start()
    signal.signal(signal.SIGTERM, _interrupt)  # stopped by a service manager: close the browser too
    port = server.server_address[1]
    for name in [args.host, *args.hostname]:
        print(f"Open http://{name}:{port}/#{server.token}", flush=True)
    print(f"Browser: {endpoint}. Ctrl+C stops.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        remote.stop()
        if process is not None:
            stop_browser(process)
    return 0


if __name__ == "__main__":
    sys.exit(main())

# cdp-remote-screen

Use a browser that runs on another machine from your phone. You see the page live and can tap, hold, swipe and type
into it. The tool talks to the browser over the Chrome DevTools Protocol, so it works with Chrome, Chromium, Brave
and Edge. You need no extension and no VNC, and the machine needs no screen.

It is made for the moments when a browser on your server or in an automation profile needs a human: a sign-in, a
"press and hold" check, a two-factor prompt, a cookie banner.

Python 3.11 or newer, no other dependencies.

![A phone showing the remote browser: address bar, tab, and a sign-in page with email and password typed in](docs/screenshot.png)

## Quick start

```sh
pip install git+https://github.com/ulliiiiiiiii/cdp-remote-screen

cdp-remote-screen --launch chromium            # starts its own browser with its own profile
# or attach to a browser that already runs with --remote-debugging-port=9222:
cdp-remote-screen --cdp http://localhost:9222
```

It prints a link with the access token, for example `http://localhost:8790/#Kq3...`. Open it in a browser.

## Gestures

The page notices a touch screen and asks the remote browser to draw at the phone's width and pixel density. Sites
show their mobile layout, and zooming in with two fingers stays sharp. On a desktop it shows the browser at its own
size.

| On the phone | In the remote browser |
|---|---|
| Tap | click, then the keyboard opens |
| Hold for half a second | press and hold the mouse button until you lift the finger |
| Swipe | scroll |
| Two fingers | zoom the picture |
| *Keyboard*, then type | text, Enter, Backspace, Tab, arrows |
| Paste | the text is inserted as if typed |

With a mouse, click, drag, wheel and keyboard work as usual. Above the picture are back, forward, reload, the address
bar and the open tabs.

## How it works

- **One WebSocket** to the browser's DevTools endpoint ([ws.py](cdp_remote_screen/ws.py) is a small RFC 6455
  client). Each tab is a flat session of that connection.
- **Pictures on a desktop:** the browser's screencast. Each frame is acknowledged at most every 0.1 s, so the
  browser never sends more than ten frames per second. A page that does not repaint sends no frames, so after 1.5 s
  of silence the tool takes a still itself.
- **Pictures on a phone:** the screencast only delivers single pixel density, which is too blurry to zoom. The tool
  takes stills instead, at most five per second and only when something changed.
- **One picture at a time:** the page asks for the next picture only after it has shown the current one. On a slow
  mobile connection old pictures never pile up. This also works in every browser, while multipart (MJPEG) streams
  are not updated reliably in Chromium-based ones.
- **Tabs:** watching never opens a tab. A tab that opens while you work (a sign-in popup) becomes the controlled
  one; when it closes, the newest remaining tab takes over. Popups that open tiny because there is no screen get the
  size of a normal sign-in window.
- **`--launch`** starts the browser with its own profile, so sign-ins stay there. On Linux it runs as a normal
  browser without a window (Ozone headless), which sites see as an ordinary desktop browser; elsewhere it uses
  headless mode. Ctrl+C or SIGTERM also stops the browser, including the processes behind a wrapper script.

## Security

There is **no password**. The token in the link is the key: whoever has it and can reach the port controls the
browser, with all its sign-ins.

- By default it listens on `localhost` only. To use it from a phone, set `--host` to the address of a private
  network interface (your LAN or a VPN such as WireGuard) and add that network with `--allow`, for example
  `--allow 192.0.2.0/24`. Never forward the port to the internet.
- Every name you use in the browser for the machine has to be given with `--hostname`. Requests with another `Host`
  header get 403, which stops DNS rebinding.
- Every call except loading the page itself needs the token in the `X-Token` header. Other web pages cannot send that header without a CORS
  preflight, and the server answers none. The token sits in the link's fragment, so it never appears in a request
  line. The server keeps it in `~/.local/state/cdp-remote-screen/token` (mode 600), the page in the browser's local
  storage; delete the file for a new one.
- Only `http` and `https` addresses can be opened. Keys are limited to editing and navigation keys plus Ctrl or Cmd
  with A, C, V, X, Y, Z and Shift+Z. Nothing that acts on the browser itself gets through: no new tab, no developer tools, no
  print, no close. The page cannot run JavaScript in the remote browser, and typed text is never logged.
- The DevTools port gives full control of the browser to anything on the machine that reaches it. `--launch` keeps
  it on the loopback address with a random port; if you start the browser yourself, do the same and use a separate
  profile.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--cdp URL` | `http://localhost:9222` | DevTools endpoint of a running browser (`http://` or `ws://`) |
| `--launch BROWSER` | | start this browser instead, e.g. `chromium`, `google-chrome`, `brave-browser` |
| `--profile DIR` | `~/.local/state/cdp-remote-screen/profile` | profile folder for `--launch` |
| `--host` | `localhost` | address to listen on |
| `--port` | `8790` | port to listen on |
| `--allow CIDR` | | client network allowed besides loopback, repeatable |
| `--hostname NAME` | | another name for this machine in the address bar, repeatable |
| `--state-dir DIR` | `~/.local/state/cdp-remote-screen` | where the token is kept |

## Development

```sh
pip install -e ".[dev]"
pytest
ruff check .
```

The tests need no browser: they run the WebSocket client against a small server in the test and the controller
against a recording fake.

## License

MIT

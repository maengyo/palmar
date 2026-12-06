"""A headless Chrome, driven over the DevTools protocol. Standard library only.

The browser half of palmar is half the product, and none of it can be checked by asking the daemon.
This is the smallest client that can open the real page and ask it questions.

**Chrome here runs with --disable-gpu and repaints in software.** That is fine for "is the label
right" and "did the tile move" and useless for anything about compositing — the drag trail in #17
cannot be seen this way, and no test here should pretend otherwise.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request

CHROME_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/opt/google/chrome/chrome",
    "/snap/bin/chromium",
) + tuple(
    # **Windows keeps Chrome in three places and none of them is on PATH.** The per-machine install
    # goes under Program Files (x86) on a 64-bit Windows 10 as often as under Program Files, and the
    # per-user one under %LOCALAPPDATA%. On the first real Windows desktop this suite met (2026-12-06)
    # Chrome was installed and every browser test skipped itself. Edge is the same engine behind the
    # same protocol and is on every Windows, so it closes the list: a Windows with no Chrome is not a
    # machine without a browser.
    os.path.join(base, *rest)
    for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                 os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", ""))
    if base
    for rest in (("Google", "Chrome", "Application", "chrome.exe"),)
) + tuple(
    os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
    for base in (os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                 os.environ.get("PROGRAMFILES", r"C:\Program Files"))
)
#: Names to look for on PATH when none of the fixed paths hit. A runner image can put it anywhere.
CHROME_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome", "msedge")


def chrome_path():
    """Where Chrome is, or None.

    **Set `PALMAR_REQUIRE_BROWSER=1` and None becomes an error instead.** Thirty-five tests skip
    themselves when this returns None, so on a machine that was supposed to have a browser — a CI
    runner — a silent skip is a green run that proved nothing. CI sets it; a laptop without Chrome
    does not, and goes on skipping."""
    chosen = os.environ.get("CHROME") or os.environ.get("CHROME_PATH")
    if chosen:
        if os.path.exists(chosen):
            return chosen
        raise RuntimeError("CHROME points at %r, which is not there" % chosen)
    for p in CHROME_PATHS:
        if os.path.exists(p):
            return p
    for name in CHROME_NAMES:
        found = shutil.which(name)
        if found:
            return found
    if os.environ.get("PALMAR_REQUIRE_BROWSER"):
        raise RuntimeError(
            "PALMAR_REQUIRE_BROWSER is set and no Chrome was found. Looked at:\n  "
            + "\n  ".join(CHROME_PATHS) + "\nand on PATH for: " + ", ".join(CHROME_NAMES))
    return None


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class WS:
    def __init__(self, url):
        rest = url[len("ws://"):]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self.s = socket.create_connection((host, int(port or 80)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall(("GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
                        "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
                        "Sec-WebSocket-Version: 13\r\n\r\n" % (path, hostport, key)).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.s.recv(4096)
        self.buf = buf.split(b"\r\n\r\n", 1)[1]
        self.next_id = 0
        self.events = []

    def _need(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, text):
        payload = text.encode()
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        m = os.urandom(4)
        self.s.sendall(head + m + bytes(b ^ m[i % 4] for i, b in enumerate(payload)))

    def _recv(self):
        while True:
            h = self._need(2)
            op = h[0] & 0x0F
            n = h[1] & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._need(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._need(8))[0]
            payload = self._need(n) if n else b""
            if op == 0x1:
                return payload.decode()
            if op == 0x8:
                raise EOFError("chrome closed the connection")

    def call(self, method, params=None, timeout=30):
        self.next_id += 1
        mid = self.next_id
        self._send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            self.s.settimeout(max(0.1, end - time.time()))
            msg = json.loads(self._recv())
            if "id" not in msg:
                self.events.append(msg)
                continue
            if msg["id"] == mid:
                if "error" in msg:
                    raise RuntimeError(method + ": " + json.dumps(msg["error"]))
                return msg.get("result", {})
        raise TimeoutError(method)

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


class Browser:
    """One headless Chrome and one page. Use it as a context manager."""

    def __init__(self, width=1400, height=860, scrollbars=False):
        self.port = free_port()
        # The system's temp directory, not a literal `/tmp`: on Windows Chrome given
        # `--user-data-dir=/tmp/...` exits at once without a word, and every class here then
        # waited out the 40s and said "chrome did not come up" (measured 2026-12-06, 22 of 22).
        self.profile = os.path.join(tempfile.gettempdir(), "palmar-test-cdp-%d" % self.port)
        self.exe = chrome_path()
        self.proc = None
        self.ws = None
        self.size = (width, height)
        # --hide-scrollbars keeps screenshots clean, and forces every scrollbar to zero width. That
        # makes anything about a scrollbar — overlapping it, being covered by it — impossible to see
        # here. A test about one has to turn it off.
        self.scrollbars = scrollbars

    def start(self):
        shutil.rmtree(self.profile, ignore_errors=True)
        self.proc = subprocess.Popen(
            [self.exe, "--headless=new", "--remote-debugging-port=%d" % self.port,
             "--user-data-dir=" + self.profile, "--no-first-run", "--no-default-browser-check",
             "--disable-gpu",
             # **Timers must run at the rate they ask for.** A page Chrome considers backgrounded has
             # its timers throttled to about one a second, and harder again after five minutes — and a
             # headless run with more than one tab open backgrounds the one under test. A test that
             # times a 280ms window then passes on its own and fails inside a long run (measured
             # 2026-09-14: six ticks from a 20ms interval across two seconds). The page drives its own
             # hold on a timer, so this is not only the test's problem.
             "--disable-background-timer-throttling",
             "--disable-backgrounding-occluded-windows",
             "--disable-renderer-backgrounding",
             *([] if self.scrollbars else ["--hide-scrollbars"]),
             "--window-size=%d,%d" % self.size, "--force-device-scale-factor=1", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.time() + 40
        while time.time() < end:
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/json/version" % self.port,
                                       timeout=1).read()
                return self
            except Exception:
                time.sleep(0.25)
        raise RuntimeError("chrome did not come up")

    def open(self, url, settle=3.5, script=None):
        """Open a page. `script` runs **before the document does**, which is the only way to change
        something the page reads at load time (navigator.platform, localStorage)."""
        # **Opening a tab is asked for more than once.** Chrome answers `/json/new` with a target that
        # is not always ready to take a DevTools socket a moment later, and the connect then sits
        # until its own timeout and gives up. Seen on this machine five times in a long run, always a
        # different test, always passing alone — a false red that teaches people to ignore reds
        # (2026-09-19, docs/reports.md). Three tries with the page thrown away in between; if Chrome
        # is really gone the last one raises exactly as before.
        last = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/json/new?%s" % (self.port, "about:blank"), method="PUT")
                t = json.loads(urllib.request.urlopen(req, timeout=20).read())
                self.ws = WS(t["webSocketDebuggerUrl"])
                break
            except Exception as e:
                last = e
                if attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))
        self.ws.call("Runtime.enable")
        self.ws.call("Log.enable")
        self.ws.call("Page.enable")
        if script:
            self.ws.call("Page.addScriptToEvaluateOnNewDocument", {"source": script})
        self.ws.call("Page.navigate", {"url": url})
        # **The tab has to be the one in front.** Chrome throttles timers in a hidden page to about one
        # a second, and harder still after five minutes hidden — and every class here opens its own tab
        # on top of the about:blank the browser started with, so the page under test was the hidden one.
        # A short interval then does not run at the rate it asks for, which made a test that times a
        # 280ms window pass on its own and fail inside a long run (measured 2026-09-14: six samples from
        # a 20ms interval over two seconds). It also matters for the page itself, which drives its own
        # hold on a timer.
        try:
            self.ws.call("Page.bringToFront")
        except Exception:
            pass                     # not fatal: only timing-sensitive tests care
        time.sleep(settle)
        return self

    def ev(self, expr, timeout=30):
        r = self.ws.call("Runtime.evaluate",
                         {"expression": expr, "returnByValue": True, "awaitPromise": True},
                         timeout=timeout)
        if r.get("exceptionDetails"):
            raise RuntimeError(json.dumps(r["exceptionDetails"])[:600])
        return r["result"].get("value")

    def errors(self):
        """Console errors and exceptions, minus the ones this environment always produces."""
        out = []
        for m in self.ws.events:
            if m.get("method") == "Runtime.exceptionThrown":
                d = m["params"]["exceptionDetails"]
                out.append("EXCEPTION " + str(d.get("text", ""))[:200])
            elif m.get("method") == "Runtime.consoleAPICalled" and m["params"]["type"] == "error":
                args = " ".join(str(a.get("value", a.get("description", "")))
                                for a in m["params"]["args"])
                out.append("ERROR " + args[:200])
        # WebGL is unavailable under --disable-gpu and the page says so on purpose.
        return [e for e in out if "WebGL" not in e]

    def shot(self, path):
        r = self.ws.call("Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(r["data"]))

    def stop(self):
        if self.ws:
            self.ws.close()
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        shutil.rmtree(self.profile, ignore_errors=True)

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()
        return False

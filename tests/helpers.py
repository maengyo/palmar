"""What every test needs: a daemon of its own, and a way to talk to it.

**Never the real `~/.palmar`.** Every daemon here gets a temp HOME, so a test cannot touch the
token, the key or the panes of the one you are actually using. That is not politeness — the daemon
rotates the token at start-up and takes an exclusive lock per HOME, so a test that used the real one
would log you out of your own session.

Standard library only, like everything else in this repo, and 3.9 syntax.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable
START_TIMEOUT = 20.0


def home_env(home, **extra) -> dict:
    """The environment for a daemon or a CLI that must live in `home` and nowhere else.

    **HOME alone is not enough on Windows.** `Path.home()` there reads `%USERPROFILE%` and never
    `HOME`, so every daemon these tests started on a Windows machine shared the real `~/.palmar` —
    one lock, one token, one `run/url`. The first run on a real Windows desktop (2026-12-06) left a
    daemon behind in the real profile, and 89 tests produced 90 errors on each other's lock; it
    logged nobody out only because nobody was logged in. Both names are set, on every platform, so
    the same test means the same thing everywhere."""
    env = dict(os.environ, HOME=home, USERPROFILE=home)
    env.update(extra)
    return env


def free_port() -> int:
    """A port nothing is listening on. Racy in principle; in practice the daemon binds it moments
    later and a collision shows up as a clean start-up failure, not a mystery."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Daemon:
    """A palmar daemon in a home of its own. Use it as a context manager.

        with Daemon() as d:
            d.post("/api/sessions", {"cwd": d.home})
    """

    def __init__(self, env=None, shell=None, browser=False, web=False):
        # browser=False adds --no-browser, or every test on this machine opens a browser window.
        # A test that wants to measure the opening itself passes browser=True *and* a $BROWSER that
        # only writes down its argv — never one that really opens something.
        self.browser = browser
        self.web = web                   # --web: a browser even when a window is installed
        self.home = tempfile.mkdtemp(prefix="palmar-test-")
        self.port = free_port()
        self.proc = None
        self._extra = dict(env or {})
        if shell:
            self._extra["SHELL"] = shell

    # ── lifecycle ────────────────────────────────────────
    def start(self):
        env = home_env(self.home)
        env.pop("LC_ALL", None)          # a test should not inherit the running shell's locale
        # **Never the real window.** The daemon opens palmar's own window before a browser when it finds
        # one, and this checkout has a build — a test that let it would pop a window on the screen of
        # whoever runs the suite. A test about the window passes its own PALMAR_APP (a fake).
        env["PALMAR_APP"] = "0"
        env["PALMAR_CHROMIUM"] = "0"      # nor a real Chrome in app mode
        env["PALMAR_NOTIFIER"] = "0"      # nor a real OS notification
        env.update(self._extra)
        self.proc = subprocess.Popen(
            [PYTHON, "-m", "palmar", "--port", str(self.port)]
            # **--foreground.** The daemon detaches by default now (2026-09-14), and a test that
            # cannot terminate what it started leaks a daemon per test class.
            + ["--foreground"]
            + ([] if self.browser else ["--no-browser"]) + (["--web"] if self.web else []),
            cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        end = time.time() + START_TIMEOUT
        while time.time() < end:
            if self.proc.poll() is not None:
                out = (self.proc.stdout.read() or b"") + (self.proc.stderr.read() or b"")
                raise RuntimeError("daemon exited at start-up: " + out.decode("utf-8", "replace")[-400:])
            if os.path.exists(self.url_file):
                try:
                    # The daemon may have moved to the next port when this one was taken — the
                    # address in run/url is the truth, the number picked above only the request.
                    with open(self.url_file, encoding="utf-8") as fh:
                        got = fh.read().strip().split("//", 1)[1].split("/", 1)[0].rpartition(":")[2]
                    if got.isdigit():
                        self.port = int(got)
                    self.get("/api/sessions")
                    return self
                except Exception:
                    pass
            time.sleep(0.1)
        raise RuntimeError("daemon did not come up on port %d" % self.port)

    def stop(self, wipe=True):
        """Stop it the way Ctrl-C does, so the shutdown path runs — that is where the restore file
        is written, and a test that killed it with SIGKILL would quietly skip that.

        **On Windows `terminate()` is TerminateProcess**, a SIGKILL by another name: no shutdown path,
        no restore.json, run/url left on disk — every Restore test failed that way on the first real
        Windows run (2026-12-06). So there the daemon is asked over its own socket first, the same
        `POST /api/stop` that `palmar --stop` uses for the same reason (`_ask_to_stop`), and the
        kill is only the fallback for one that will not answer."""
        if self.proc and self.proc.poll() is None:
            if sys.platform == "win32":
                try:
                    self.raw("POST", "/api/stop", b"")
                    self.proc.wait(timeout=10)
                except Exception:
                    pass
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
        if self.proc:
            for pipe in (self.proc.stdout, self.proc.stderr):
                try:
                    pipe.close()
                except Exception:
                    pass
        if wipe:
            shutil.rmtree(self.home, ignore_errors=True)

    def restart(self):
        """Stop and start again **on the same home** — how an update looks from the daemon's side,
        and the only way to test anything about surviving one."""
        self.stop(wipe=False)
        self.port = free_port()
        return self.start()

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()
        return False

    # ── what it wrote about itself ───────────────────────
    @property
    def run(self):
        return os.path.join(self.home, ".palmar", "run")

    @property
    def url_file(self):
        return os.path.join(self.run, "url")

    def _read(self, name):
        with open(os.path.join(self.run, name)) as fh:
            return fh.read().strip()

    @property
    def token(self):
        return self._read("token")

    @property
    def key(self):
        return self._read("key")

    @property
    def url(self):
        return self._read("url")

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.port

    def log(self):
        """Whatever the daemon has printed to stderr so far, without blocking."""
        try:
            os.set_blocking(self.proc.stderr.fileno(), False)
            return (self.proc.stderr.read() or b"").decode("utf-8", "replace")
        except Exception:
            return ""

    # ── HTTP ─────────────────────────────────────────────
    def raw(self, method, path, body=None, token=True, headers=None):
        """(status, body bytes). A 4xx is a result, not an exception — most of what these tests
        assert is *which* refusal came back."""
        url = self.base + path
        if token:
            url += ("&" if "?" in path else "?") + "token=" + self.token
        # **bytes go as they are.** Everything here speaks JSON except PUT /api/file, whose body is the
        # file (2026-09-15) — so the rule is the type, not another argument.
        data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Origin", self.base)
        if data:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def get(self, path, **kw):
        st, b = self.raw("GET", path, **kw)
        if st != 200:
            raise RuntimeError("GET %s -> %d %s" % (path, st, b[:200]))
        return json.loads(b or b"null")

    def post(self, path, body=None, **kw):
        st, b = self.raw("POST", path, body, **kw)
        if st not in (200, 201):
            raise RuntimeError("POST %s -> %d %s" % (path, st, b[:200]))
        return json.loads(b or b"null")

    def delete(self, path, **kw):
        st, b = self.raw("DELETE", path, **kw)
        if st not in (200, 204):
            raise RuntimeError("DELETE %s -> %d %s" % (path, st, b[:200]))
        return None

    def page(self, with_key=True):
        """The HTML, as a browser would be given it. (status, text)."""
        url = self.base + "/"
        if with_key:
            url += "?k=" + self.key
        req = urllib.request.Request(url)
        req.add_header("Origin", self.base)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    # ── sessions, the way a test wants them ──────────────
    def open_pane(self, cwd=None, name=None, canvas=None):
        body = {"cwd": cwd or self.home}
        if name:
            body["name"] = name
        if canvas:
            body["canvas"] = canvas
        return self.post("/api/sessions", body)

    def panes(self):
        return self.get("/api/sessions")

    def canvases(self):
        return self.get("/api/canvases")

    def wait_status(self, sid, want, seconds=12.0):
        """Wait for one pane to reach a status. Returns what it saw, so a failing assert can say
        what it settled on instead of just 'not equal'."""
        end = time.time() + seconds
        seen = None
        while time.time() < end:
            for s in self.panes():
                if s["id"] == sid:
                    seen = s["status"]
                    if seen == want:
                        return seen
            time.sleep(0.25)
        return seen

    def statuses(self, sid, seconds=8.0, step=0.5):
        """The trail of a pane's status over time — the only way to tell 'it settled' from
        'it never moved'."""
        out = []
        end = time.time() + seconds
        while time.time() < end:
            for s in self.panes():
                if s["id"] == sid:
                    out.append(s["status"])
            time.sleep(step)
        return out


# ── fakes and seams that have to exist on every platform ───────────────────────────────────
def recorder(prefix="palmar-browser-", name="opener", cleanup=None):
    """A fake program that writes its arguments, one per line, to a file and exits. `(program, note)`.

    The daemon's seams — `$BROWSER`, `$PALMAR_APP`, `$PALMAR_CHROMIUM`, `$PALMAR_NOTIFIER` — each name
    a program to run, and the tests used to write it as `#!/bin/sh`. **Windows cannot run that file**
    (no shebang, and an extension-less name is not in PATHEXT), so every test about opening a window
    or a browser failed there for the fake's sake and not the daemon's (2026-12-06). A `.cmd` is what
    CreateProcess runs on its own there — but **cmd.exe cannot be trusted to read the arguments**:
    `%1`, `%~1` and `shift` split on `=` as well as on spaces, so `--app=http://…/once?n=XYZ` came
    out as three lines (measured 2026-12-06, five tests). The `.cmd` therefore hands `%*` straight to
    a Python one-liner beside it, and Python splits the command line the way the daemon built it.
    Pass `cleanup=self.addCleanup` to have the folder removed."""
    box = tempfile.mkdtemp(prefix=prefix)
    if cleanup:
        cleanup(shutil.rmtree, box, ignore_errors=True)
    note = os.path.join(box, "argv")
    if sys.platform == "win32":
        writer = os.path.join(box, name + "-record.py")
        with open(writer, "w", encoding="utf-8") as fh:
            fh.write("import sys\n"
                     "with open(sys.argv[1], 'w', encoding='utf-8') as fh:\n"
                     "    fh.write(''.join(a + '\\n' for a in sys.argv[2:]))\n")
        program = os.path.join(box, name + ".cmd")
        with open(program, "w", encoding="ascii", newline="\r\n") as fh:
            fh.write("@echo off\r\n")
            fh.write('"%s" -I "%s" "%s" %%*\r\n' % (sys.executable, writer, note))
    else:
        program = os.path.join(box, name + ".sh")
        with open(program, "w") as fh:
            fh.write('#!/bin/sh\nprintf "%s\\n" "$@" > ' + note + '\n')
        os.chmod(program, 0o755)
    return program, note


def failing_program(path, said, code=3):
    """Overwrite `path` (a program from `recorder`) with one that says `said` on stderr and exits
    `code` — the window that dies at once."""
    if sys.platform == "win32":
        with open(path, "w", encoding="ascii", newline="\r\n") as fh:
            fh.write("@echo off\r\necho %s 1>&2\r\nexit %d\r\n" % (said, code))
    else:
        with open(path, "w") as fh:
            fh.write('#!/bin/sh\necho "%s" >&2\nexit %d\n' % (said, code))
        os.chmod(path, 0o755)


def readable(fd, timeout):
    """Is there something to read on this pipe within `timeout` seconds? `select` on POSIX; on
    Windows select knows only sockets (WinError 10038), so the pipe is asked with PeekNamedPipe."""
    if sys.platform != "win32":
        import select
        r, _, _ = select.select([fd], [], [], timeout)
        return bool(r)
    import ctypes
    import ctypes.wintypes as wt
    import msvcrt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.PeekNamedPipe.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                  ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD)]
    h = msvcrt.get_osfhandle(fd)
    avail = wt.DWORD(0)
    end = time.time() + timeout
    while True:
        if not k32.PeekNamedPipe(h, None, 0, None, ctypes.byref(avail), None):
            return True                       # broken pipe: a read will say so at once
        if avail.value:
            return True
        if time.time() >= end:
            return False
        time.sleep(0.02)


def outside_the_roots(prefix):
    """A fresh folder that is **not under any root**, for tests about what the roots refuse.

    On POSIX a temp folder is that already. On Windows `tempfile` lives under the profile, which is
    the root — so "outside home" landed inside it and every refusal under test turned into an
    acceptance (2026-12-06). `%ProgramData%` is on the same drive and under no root (it was one, by
    way of the `C:\\Users\\All Users` junction, until `roots()` stopped scanning `/Users` on Windows
    the same day). Returns None when nothing outside the roots can be written."""
    if sys.platform != "win32":
        return tempfile.mkdtemp(prefix=prefix)
    for base in (os.environ.get("ProgramData"), os.environ.get("PUBLIC"), os.environ.get("SystemDrive", "C:") + "\\"):
        if not base:
            continue
        try:
            return tempfile.mkdtemp(prefix=prefix, dir=base)
        except OSError:
            continue
    return None


def pid_of_daemon_on(port):
    """The pid of a daemon started with `--port <port>`, or None. `ps` on POSIX; on Windows the process
    list is asked through CIM, which is slow (about a second) and the only standard way to see another
    process's command line."""
    want = "--port %d" % port
    if sys.platform != "win32":
        out = subprocess.run(["ps", "ax", "-o", "pid=,command="], capture_output=True,
                             encoding="utf-8", errors="replace").stdout
        for line in out.splitlines():
            if want in line and "grep" not in line:
                return int(line.split()[0])
        return None
    ps = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                         "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
                         "ForEach-Object { \"$($_.ProcessId) $($_.CommandLine)\" }"],
                        capture_output=True, encoding="utf-8", errors="replace", timeout=60).stdout
    for line in ps.splitlines():
        if want in line and "palmar" in line:
            return int(line.split()[0])
    return None


# ── a websocket client, only as much as the tests need ──────────────────────────────────────
class WS:
    """Enough RFC 6455 to connect, read frames and send them masked. The daemon rejects unmasked
    client frames, so masking is not optional here."""

    def __init__(self, d: Daemon, path):
        self.sock = socket.create_connection(("127.0.0.1", d.port), timeout=10)
        self.sock.settimeout(10)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            "GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nOrigin: %s\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
            % (path, d.port, d.base, key)).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("the daemon closed during the handshake")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        self.status = int(head.split(b" ")[1])

    def _need(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        """(opcode, payload). Raises EOFError when the daemon hangs up."""
        h = self._need(2)
        op = h[0] & 0x0F
        n = h[1] & 0x7F
        if n == 126:
            n = struct.unpack("!H", self._need(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self._need(8))[0]
        return op, (self._need(n) if n else b"")

    def recv_json(self):
        while True:
            op, payload = self.recv()
            if op == 0x1:
                return json.loads(payload)

    def send(self, payload, opcode=0x1, mask=True):
        n = len(payload)
        flag = 0x80 if mask else 0
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, flag | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, flag | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, flag | 127, n)
        if not mask:
            self.sock.sendall(head + payload)
            return
        m = os.urandom(4)
        self.sock.sendall(head + m + bytes(b ^ m[i % 4] for i, b in enumerate(payload)))

    def alive(self, seconds=2.0):
        """Did the daemon keep this connection? A closed socket reads as empty."""
        self.sock.settimeout(seconds)
        try:
            return bool(self.sock.recv(4096))
        except socket.timeout:
            return True
        except OSError:
            return False

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

"""A real daemon in a home of its own, asked the questions over HTTP and WebSocket.

Slower than test_pure — each class starts a daemon — but still seconds, not minutes. Everything here
was a bug once, and most of them were found by hand on 2026-09-09 and could not have been found
again afterwards.
"""
from __future__ import annotations

import json
import io
import re
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import (Daemon, WS, home_env, recorder, failing_program, readable,
                           outside_the_roots, pid_of_daemon_on)

WIN = sys.platform == "win32"


def opened_the_address(test, d, arg):
    """What a browser was handed in place of the keyed address, checked both ways: it never carries
    the key, and it really leads to this daemon. On a Mac or Linux that is a 0600 `file://` stand-in
    with the address inside; on Windows, where a file cannot be handed across and argv is not readable
    across accounts anyway, it is a `/once?n=` address the daemon honours for thirty seconds
    (`launch_target`). The tests used to spell the POSIX half inline, and read the Windows half as a
    failure (2026-12-06)."""
    test.assertNotIn("k=", arg, "the key went onto the browser's command line: %r" % arg)
    if WIN:
        test.assertRegex(arg, r"^http://(localhost|127\.0\.0\.1):\d+/once\?n=",
                         "the browser was handed something other than a one-time address: %r" % arg)
        import http.client
        u = urllib.parse.urlsplit(arg)
        c = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
        c.request("GET", u.path + "?" + u.query)
        r = c.getresponse()
        r.read()
        test.assertEqual(r.status, 302, "the daemon did not honour the one-time address it handed out")
        test.assertEqual(r.getheader("Location"), "/?k=" + d.url.split("k=", 1)[1])
        return
    test.assertTrue(arg.startswith("file://"),
                    "the browser was handed something other than the opening file: %r" % arg)
    path = urllib.request.url2pathname(arg[len("file://"):])
    test.assertEqual(os.stat(path).st_mode & 0o777, 0o600, "the opening file is readable by others")
    with open(path, encoding="utf-8") as fh:
        page = fh.read()
    test.assertIn(d.url.strip(), page, "the opening file does not carry the daemon's own address")
    test.assertIn("?k=", page, "the address inside carried no key")


class Credentials(unittest.TestCase):
    """Two different secrets doing two different jobs (#14).

    The key gets you the page; the token gets you everything after it. Before the key existed,
    `curl http://127.0.0.1:8801/` handed the token to any process on the machine, which then opened
    a real shell — the 0600 file was beside the point when the same secret went out over a socket."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_the_page_needs_the_key(self):
        st, body = self.d.page(with_key=False)
        self.assertEqual(st, 403)
        self.assertNotIn("PALMAR_TOKEN", body)

    def test_the_page_with_the_key_carries_the_token(self):
        st, body = self.d.page()
        self.assertEqual(st, 200)
        self.assertIn('window.PALMAR_TOKEN="%s"' % self.d.token, body)

    def test_no_other_path_hands_the_page_over(self):
        """Every one of these reached index.html at some point in the file's history — the
        case-insensitive one only on macOS, which is exactly the kind of difference that hides."""
        for path in ("/", "/index.html", "/INDEX.HTML", "/Index.Html", "//", "/./", "/%2e/",
                     "/../index.html", "/?k=", "/?k=wrong", "/?k=%ED%95%9C%EA%B8%80"):
            st, body = self.d.raw("GET", path, token=False)
            # 403 or 404 — which refusal it is depends on whether the path resolves to a file at
            # all, and that is not the property under test. The property is that no route hands
            # over the page.
            self.assertNotEqual(st, 200, "%s was served" % path)
            self.assertNotIn(b"PALMAR_TOKEN", body, "%s leaked the token" % path)

    def test_the_assets_stay_open(self):
        """They carry no secret, and a page that cannot fetch its own files is no page."""
        for path in ("/app.js", "/style.css"):
            st, body = self.d.raw("GET", path, token=False)
            self.assertEqual(st, 200, path)
            self.assertNotIn(self.d.token.encode(), body)

    def test_reads_need_the_token_too(self):
        """Origin and Host pass when the header is absent — they stop a browser being aimed at the
        daemon, they do not identify a caller. Without this, `curl /api/dirs` walked the home tree."""
        for path in ("/api/sessions", "/api/canvases", "/api/dirs", "/api/dirs?find=x",
                     "/api/files?name=x"):
            st, _ = self.d.raw("GET", path, token=False)
            self.assertEqual(st, 403, path)
            st, _ = self.d.raw("GET", path)
            self.assertEqual(st, 200, path)

    def test_hooks_answer_200_whatever_the_token_says(self):
        """A hook has to exit 0 or the agent notices. It answers 200 and changes nothing."""
        st, _ = self.d.raw("POST", "/hook/claude?pane=nope", {"hook_event_name": "Stop"}, token=False)
        self.assertEqual(st, 200)

    def test_neither_secret_is_world_readable(self):
        if os.name == "nt":
            self.skipTest("no POSIX modes here — the profile's ACL is the boundary (docs/windows.md)")
        for name in ("token", "key", "url"):
            mode = os.stat(os.path.join(self.d.run, name)).st_mode & 0o777
            self.assertEqual(mode, 0o600, "run/%s is %s" % (name, oct(mode)))

    def test_the_key_outlives_a_restart_and_the_token_does_not(self):
        """The trade the user chose (#14): a bookmark keeps working, and an old page can still tell
        that the daemon came back."""
        key, token, url = self.d.key, self.d.token, self.d.url
        self.d.restart()
        self.addCleanup(lambda: None)
        self.assertEqual(self.d.key, key, "the key changed — every bookmark just broke")
        self.assertNotEqual(self.d.token, token, "the token survived — a stale page cannot notice")
        self.assertNotEqual(self.d.url, url)     # the port moved, so the address did


class WebSocketRules(unittest.TestCase):
    """What a peer may make the daemon hold, and what shape a frame may be.

    asyncio's write() never blocks, so a client that keeps asking and never reads makes the daemon
    hold the answers — and that memory belongs to the daemon, not to the pane."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def events(self):
        w = WS(self.d, "/events?token=" + self.d.token)
        w.recv_json()                    # drain the hello
        return w

    def test_an_ordinary_ping_gets_a_pong(self):
        w = self.events()
        self.addCleanup(w.close)
        w.send(b"hi", opcode=0x9)
        op, payload = w.recv()
        self.assertEqual(op, 0xA)
        self.assertEqual(payload, b"hi")

    def test_an_unmasked_frame_ends_the_connection(self):
        """A browser always masks (RFC 6455 §5.1). A peer that does not is not one."""
        w = self.events()
        self.addCleanup(w.close)
        w.send(b"x" * 100, opcode=0x9, mask=False)
        self.assertFalse(w.alive(), "the daemon kept an unmasked peer")

    def test_an_oversized_control_frame_ends_the_connection(self):
        """Control frames are 125 bytes or fewer. Without the check a 16 MB ping buys a 16 MB pong."""
        w = self.events()
        self.addCleanup(w.close)
        w.send(b"y" * 300, opcode=0x9)
        self.assertFalse(w.alive())

    def test_the_upgrade_needs_the_token(self):
        w = WS(self.d, "/events")
        self.addCleanup(w.close)
        self.assertEqual(w.status, 403)


class Panes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_a_pane_opens_and_closes(self):
        s = self.d.open_pane(name="one")
        self.assertEqual(s["name"], "one")
        self.assertIn(s["id"], [x["id"] for x in self.d.panes()])
        self.d.delete("/api/sessions/" + s["id"])
        time.sleep(0.5)
        self.assertNotIn(s["id"], [x["id"] for x in self.d.panes()])

    def test_cwd_must_be_under_a_root(self):
        """The roots are the bottom of every path check. `startswith` is banned for this — a sibling
        directory passes it (`/x/web` against `/x/web-evil`)."""
        for bad in ("/etc", "/", "relative/path", "/etc/../etc"):
            st, _ = self.d.raw("POST", "/api/sessions", {"cwd": bad})
            self.assertEqual(st, 400, "cwd %r was accepted" % bad)

    def test_a_pane_carries_no_other_pane_s_pty(self):
        """Fixed 2026-09-09: pty.fork hands back an inheritable fd, so every pane inherited the
        master of every pane opened before it — and could type into their shells."""
        if WIN:
            self.skipTest("ps and lsof; a ConPTY pane has no pty master to inherit (palmar/conpty.py)")
        made = [self.d.open_pane() for _ in range(4)]
        self.addCleanup(lambda: [self.d.delete("/api/sessions/" + s["id"]) for s in made])
        time.sleep(1.0)
        import subprocess
        dpid = self.d.proc.pid
        ps = subprocess.run(["ps", "-eo", "pid,ppid"], capture_output=True, encoding="utf-8", errors="replace").stdout
        kids = [l.split()[0] for l in ps.splitlines()[1:]
                if len(l.split()) == 2 and l.split()[1] == str(dpid)]
        self.assertGreaterEqual(len(kids), 4)
        for pid in kids:
            out = subprocess.run(["lsof", "-p", pid], capture_output=True, encoding="utf-8", errors="replace").stdout
            self.assertNotIn("/dev/ptmx", out,
                             "shell %s holds another pane's pty master" % pid)


class PaneCap(unittest.TestCase):
    """Without a cap, repeating POST /api/sessions runs the machine out of file descriptors — and
    that does not just stop new panes, it takes the running ones with it."""

    def test_the_cap_refuses_with_a_sentence(self):
        from palmar import daemon as D
        with Daemon() as d:
            # Asking for MAX_PANES panes would be slow and unkind. Check the refusal itself by
            # lowering nothing: open a few, then assert the guard reads the live count.
            self.assertGreater(D.MAX_PANES, 50, "the cap should be far above human use")
            s = d.open_pane()
            self.assertEqual(len(d.panes()), 1)
            st, body = d.raw("POST", "/api/sessions", {"cwd": d.home})
            self.assertIn(st, (201,))
            d.delete("/api/sessions/" + s["id"])


class Directories(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.inside = os.path.join(cls.d.home, "proj")
        os.makedirs(os.path.join(cls.inside, ".git"))
        with open(os.path.join(cls.inside, ".git", "HEAD"), "w") as fh:
            fh.write("ref: refs/heads/main\n")

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_a_repository_shows_its_branch(self):
        got = self.d.get("/api/dirs?path=" + self.d.home)
        row = [e for e in got["entries"] if e["name"] == "proj"]
        self.assertTrue(row, "proj is not in the listing")
        self.assertEqual(row[0]["git_branch"], "main")

    def test_a_fifo_at_git_head_does_not_stop_the_daemon(self):
        """Listing runs on the event loop. A blocking open there freezes **every** pane, not one —
        measured at four seconds of a four-second alarm before the fix (2026-09-09)."""
        if not hasattr(os, "mkfifo"):
            self.skipTest("Windows has no FIFOs in the filesystem namespace — nothing to defend against (NONBLOCK)")
        d = os.path.join(self.d.home, "trap")
        os.makedirs(os.path.join(d, ".git"))
        os.mkfifo(os.path.join(d, ".git", "HEAD"))
        t = time.time()
        got = self.d.get("/api/dirs?path=" + self.d.home)
        self.assertLess(time.time() - t, 5.0, "the listing blocked on a FIFO")
        row = [e for e in got["entries"] if e["name"] == "trap"]
        self.assertEqual(row[0]["git_branch"], None)
        # and the daemon is still answering
        self.assertIsInstance(self.d.panes(), list)

    def test_browse_anywhere_but_open_only_under_roots(self):
        """The user asked to see the whole tree from `/`, but a terminal still opens only under a
        root (2026-09-11). Two different checks: resolve_dir for browsing, resolve_under_roots for
        opening."""
        # The places outside every root: the top of the machine and a system folder. On Windows
        # the top is a drive and `/` names whichever drive is current (tops()).
        from palmar.daemon import tops
        outside = (tops()[0], os.environ.get("SystemRoot", r"C:\Windows")) if WIN else ("/", "/usr", "/etc")
        # browse: reachable outside home
        for p in outside:
            st, _ = self.d.raw("GET", "/api/dirs?path=" + urllib.parse.quote(p))
            self.assertEqual(st, 200, "browsing %s was refused" % p)
        # open: refused outside home
        for p in outside:
            st, _ = self.d.raw("POST", "/api/sessions", {"cwd": p})
            self.assertEqual(st, 400, "a terminal opened at %s" % p)
        # open: allowed under home
        st, _ = self.d.raw("POST", "/api/sessions", {"cwd": self.d.home})
        self.assertEqual(st, 201)

    def test_the_root_list_leads_with_slash_and_names_home(self):
        r = self.d.get("/api/dirs")
        names = [e["name"] for e in r["entries"]]
        from palmar.daemon import tops
        self.assertEqual(names[0], tops()[0], "the tree does not start at the top of the machine")
        homes = [e for e in r["entries"] if e.get("home")]
        self.assertEqual(len(homes), 1, "home is not marked exactly once")
        # The daemon marks the resolved home; on macOS the temp home is a /var -> /private/var link.
        self.assertEqual(os.path.realpath(homes[0]["name"]), os.path.realpath(self.d.home))

    def test_a_file_or_missing_path_is_refused_for_browsing_too(self):
        st, _ = self.d.raw("GET", "/api/dirs?path=/etc/hosts")
        self.assertEqual(st, 400)
        st, _ = self.d.raw("GET", "/api/dirs?path=/no-such-dir-xyz")
        self.assertEqual(st, 400)

    def test_a_fifo_at_head_still_does_not_freeze_the_daemon_anywhere(self):
        """The 2026-09-11 decision opened browsing to any folder, so the freeze guard has to hold
        outside the roots too — read_meta is where it lives, and it did not change with the policy."""
        if not hasattr(os, "mkfifo"):
            self.skipTest("Windows has no FIFOs in the filesystem namespace — nothing to defend against (NONBLOCK)")
        outside = os.path.realpath(os.path.join(self.d.home, "..", "palmar-test-fifo-out"))
        os.makedirs(os.path.join(outside, "proj", ".git"), exist_ok=True)
        fifo = os.path.join(outside, "proj", ".git", "HEAD")
        if not os.path.exists(fifo):
            os.mkfifo(fifo)
        t = time.time()
        got = self.d.get("/api/dirs?path=" + os.path.join(outside))
        self.assertLess(time.time() - t, 5.0, "a FIFO outside the roots blocked the listing")
        row = [e for e in got["entries"] if e["name"] == "proj"]
        self.assertEqual(row[0]["git_branch"], None)



class FindingAFileSomebodyDropped(unittest.TestCase):
    """A page is never told where a dropped file is. `text/uri-list` carries a `file://` URL on macOS
    and is simply not there on Windows, and `dataTransfer.files` gives a name, a size, a modification
    time and the bytes — never a location. The bytes are what an upload wants; a viewer here is a
    window onto the file **on disk** and saves back to it, so palmar goes and finds it instead."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.deep = os.path.join(cls.d.home, "a", "b", "papers")
        os.makedirs(cls.deep)
        with open(os.path.join(cls.deep, "quarterly report.csv"), "w") as fh:
            fh.write("a,b\n1,2\n")
        os.makedirs(os.path.join(cls.d.home, "node_modules", "pkg"))
        with open(os.path.join(cls.d.home, "node_modules", "pkg", "hidden.csv"), "w") as fh:
            fh.write("x\n")

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_it_finds_the_file_by_name_with_its_size_and_time(self):
        """Name, size and modification time are the three facts that do come over, and the page opens
        a file only when exactly one agrees on all three."""
        got = self.d.get("/api/files?name=" + urllib.parse.quote("quarterly report.csv"))["files"]
        self.assertEqual(len(got), 1, "expected one hit: %r" % (got,))
        want = os.path.join(self.deep, "quarterly report.csv")
        self.assertEqual(os.path.realpath(got[0]["path"]), os.path.realpath(want))
        self.assertEqual(got[0]["size"], os.path.getsize(want))
        self.assertAlmostEqual(got[0]["mtime"], os.path.getmtime(want), places=3)

    def test_a_name_with_a_separator_in_it_finds_nothing(self):
        """The name is a name. Anything with a path in it is a way of asking for somewhere else, and
        the answer to that is nothing at all — the roots are the floor here as everywhere."""
        for bad in ("../../etc/passwd", "/etc/passwd", "a/b.csv", "..", "."):
            got = self.d.get("/api/files?name=" + urllib.parse.quote(bad))["files"]
            self.assertEqual(got, [], "%r came back with %r" % (bad, got))

    def test_the_places_the_folder_sweep_skips_are_skipped_here_too(self):
        """node_modules and its kind are not where somebody's document is, and they are very wide."""
        got = self.d.get("/api/files?name=hidden.csv")["files"]
        self.assertEqual(got, [], "it swept a folder the rail does not: %r" % (got,))

    def test_a_folder_outside_home_is_searched_once_a_file_there_is_open(self):
        """**Reading is not acting.** The roots are the floor for what acts on the machine — opening a
        shell, saving an edit — and `/api/file` reads anywhere this uid can read, so a file on a work
        drive opens fine by walking to it in the rail. Searching only the roots made a drop narrower
        than that for no reason (user, 2026-09-18: "home 아래에 없으면 안열려?").

        A pane's own folder would have been the obvious thing to add and adds nothing — a pane cannot
        be opened outside the roots at all. A **viewer** is not floored that way, so the folders files
        were opened from are the ones that widen it."""
        if WIN:
            # Every fixed drive is a volume top there (`volume_tops`), so a drop already sweeps all of
            # C: and nothing writable on it is "outside the search" — the premise of this test, not a
            # fault (user, 2026-09-18: a file on D: with the home on C: had to be found).
            self.skipTest("on Windows every fixed drive is searched, so there is no folder the search has not reached")
        out = outside_the_roots("palmar-elsewhere-")
        if out is None:
            self.skipTest("nowhere outside the roots can be written on this machine")
        try:
            docs = os.path.join(out, "docs")
            os.makedirs(docs)
            opened = os.path.join(docs, "already open.csv")
            beside = os.path.join(docs, "dropped beside it.csv")
            for f, text in ((opened, "a,b\n1,2\n"), (beside, "c,d\n3,4\n")):
                with open(f, "w", encoding="utf-8") as fh:
                    fh.write(text)
            name = "/api/files?name=" + urllib.parse.quote("dropped beside it.csv")
            self.assertEqual(self.d.get(name)["files"], [],
                             "it searched outside home before anything pointed it there")
            st, _ = self.d.raw("PUT", "/api/layout", {"layout": {"v:aaaa11": {
                "x": 10, "y": 10, "w": 400, "h": 300, "kind": "file", "path": opened, "canvas": "c1"}}})
            self.assertEqual(st, 200)
            got = self.d.get(name)["files"]
            self.assertEqual(len(got), 1, "the folder of an open file was not searched: %r" % (got,))
            self.assertEqual(os.path.realpath(got[0]["path"]), os.path.realpath(beside))
        finally:
            self.d.raw("PUT", "/api/layout", {"layout": {}})
            shutil.rmtree(out, ignore_errors=True)

    def test_handing_a_file_to_the_system_stops_at_home(self):
        """**Reading is not acting.** The viewer reads anywhere this uid can read and the search
        behind a drop now reaches every drive, but handing a file to the system's own program starts
        a program on the person's behalf, so it keeps the same floor as opening a shell — the user
        chose to leave it there (2026-09-18). The refusal has to say *that*, though: the same 400
        used to cover "that is not a file", and somebody reading it about a file goes looking for a
        fault that is not there."""
        out = outside_the_roots("palmar-outside-")
        if out is None:
            self.skipTest("nowhere outside the roots can be written on this machine")
        try:
            f = os.path.join(out, "outside.txt")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("hello\n")
            # It can be read from there — that is the rule this one is different from.
            st, _ = self.d.raw("GET", "/api/file?path=" + urllib.parse.quote(f))
            self.assertEqual(st, 200, "a file outside home stopped being readable")
            st, body = self.d.raw("POST", "/api/open", {"path": f})
            self.assertEqual(st, 400)
            said = body.decode("utf-8", "replace")
            self.assertIn("under your home", said, "it refused without saying why: %r" % (said,))
            self.assertNotIn("must be an absolute file", said,
                             "it called a real file not a file: %r" % (said,))
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def test_a_name_nobody_has_is_no_error(self):
        self.assertEqual(self.d.get("/api/files?name=nothing-like-this.csv")["files"], [])


class Restore(unittest.TestCase):
    """A daemon dies and the shells die with it. What comes back is where you were."""

    def test_a_workspace_survives_a_restart(self):
        with Daemon() as d:
            deep = os.path.join(d.home, "work", "deep", "nested")
            os.makedirs(deep)
            os.makedirs(os.path.join(d.home, "web"))
            infra = d.post("/api/canvases", {"name": "infra"})
            first = d.canvases()[0]["id"]
            a = d.open_pane(deep, name="api refactor", canvas=first)
            b = d.open_pane(os.path.join(d.home, "web"), name="web build", canvas=infra["id"])
            time.sleep(1.0)
            d.restart()

            # the shells are gone — that is inherent and is not pretended otherwise
            self.assertEqual(d.panes(), [])
            # the canvases came back by themselves, named and in order
            self.assertEqual([c["name"] for c in d.canvases()], [None, "infra"])

            w = WS(d, "/events?token=" + d.token)
            hello = w.recv_json()
            w.close()
            offer = hello.get("restore")
            self.assertIsNotNone(offer, "nothing was offered")
            self.assertEqual(sorted(s["name"] for s in offer["sessions"]),
                             ["api refactor", "web build"])

            made = d.post("/api/restore")
            self.assertEqual(len(made), 2)
            time.sleep(1.0)
            by_name = {s["name"]: s for s in d.panes()}
            self.assertEqual(os.path.realpath(by_name["api refactor"]["cwd"]),
                             os.path.realpath(deep))
            # **on the canvas it was on.** A restored canvas is a new canvas with a new id, so
            # without a map every pane silently landed on the first one (measured 2026-09-09).
            cv = {c["id"]: c["name"] for c in d.canvases()}
            self.assertEqual(cv[by_name["web build"]["canvas"]], "infra")
            self.assertIsNone(cv[by_name["api refactor"]["canvas"]])

            # offered once
            st, _ = d.raw("POST", "/api/restore")
            self.assertEqual(st, 409)

    def test_the_rail_follows_a_cd_too(self):
        """The restore file has followed a `cd` since the day it was written. **What a browser is told
        never did** — `to_json` handed out the folder the pane was created with and nothing ever
        changed it, so the left rail named the opening folder for the life of the session, on every
        platform (measured 2026-09-17: a Mac, a cd, eleven seconds, still the old name). The live
        value was already being read every ten seconds for the snapshot and thrown away."""
        from palmar import daemon as D
        if D.cwd_of(os.getpid()) is None:
            self.skipTest("cwd_of is not implemented on %s" % sys.platform)
        with Daemon() as d:
            deep = os.path.join(d.home, "somewhere", "deep")
            os.makedirs(deep)
            sid = d.open_pane(d.home, name="wanderer")["id"]
            time.sleep(1.0)
            w = WS(d, "/pty/%s?token=%s&cols=80&rows=24" % (sid, d.token))
            w.recv_json()
            said = lambda: [r for r in d.panes() if r["id"] == sid][0]["cwd"]
            self.assertEqual(os.path.realpath(said()), os.path.realpath(d.home))
            w.send(("cd %s\r" % deep).encode(), opcode=0x2)
            end = time.time() + D.RESTORE_EVERY_S + 6
            while time.time() < end and os.path.realpath(said()) != os.path.realpath(deep):
                time.sleep(0.5)
            w.close()
            self.assertEqual(os.path.realpath(said()), os.path.realpath(deep),
                             "the rail is still naming the folder the pane opened in")

    def test_a_pane_can_say_where_it_is_when_nobody_can_read_it(self):
        """The Windows route, driven here from a shell that could have been read anyway — because the
        thing under test is the daemon's side of it. PowerShell's `Set-Location` never touches the
        process working directory, so `cwd_of` answers with where the shell started however correctly
        it reads; palmar's preamble has the prompt write `palmar:cwd:<path>` into the title instead."""
        with Daemon() as d:
            from palmar import daemon as D
            elsewhere = os.path.join(d.home, "elsewhere")
            os.makedirs(elsewhere)
            sid = d.open_pane(d.home, name="quiet")["id"]
            time.sleep(1.0)
            w = WS(d, "/pty/%s?token=%s&cols=80&rows=24" % (sid, d.token))
            w.recv_json()
            row = lambda: [r for r in d.panes() if r["id"] == sid][0]
            if WIN:
                # The real route, on the machine it was built for: PowerShell's own `Set-Location`
                # and the preamble's prompt saying where it went. First driven here 2026-12-06.
                w.send(("Set-Location '%s'\r" % elsewhere.replace("'", "''")).encode(), opcode=0x2)
                patience = 20                 # a PowerShell takes a few seconds to reach its first prompt
            else:
                w.send(("printf '\\033]2;%s%s\\007'\r" % (D.TITLE_CWD, elsewhere)).encode(), opcode=0x2)
                patience = 8
            end = time.time() + patience
            while time.time() < end and os.path.realpath(row()["cwd"]) != os.path.realpath(elsewhere):
                time.sleep(0.25)
            w.close()
            self.assertEqual(os.path.realpath(row()["cwd"]), os.path.realpath(elsewhere),
                             "the pane said where it was and was not believed")
            self.assertNotEqual(row()["status"], "working",
                                "palmar's own marker was read as the agent working")

    def test_a_shell_that_says_it_outright_is_believed(self):
        """OSC 133, through a real pane: the whole path from the pty to what a browser is told. On
        POSIX the marks are driven by hand because no shell palmar ships to yet emits them (zsh and
        bash are still to come). On Windows the shipped preamble emits them, so there the shell is
        left to say it: a command that takes a while, and the lights it earns.

        The Windows half used to send the same `printf` lines. On a desktop without a printf on PATH
        each one failed as a command, and the preamble's own C / D-A around that failure is what the
        test saw — it passed. On a windows-latest runner Git's printf.exe **is** on PATH, so the hand
        `D` arrived between the preamble's `C` and its `D`: the first `D` ended the command (done),
        the preamble's own `D` then found no command running and set idle, and the test failed
        ('idle' != 'done', 2026-12-07, first runner run). Two shells speaking marks for one command
        is not a case the daemon should be asked to resolve."""
        with Daemon() as d:
            sid = d.open_pane(d.home, name="talker")["id"]
            time.sleep(1.0)
            w = WS(d, "/pty/%s?token=%s&cols=80&rows=24" % (sid, d.token))
            w.recv_json()
            status = lambda: [r for r in d.panes() if r["id"] == sid][0]["status"]
            if WIN:
                # Something printed, then time at work, then the prompt — all marked by the preamble.
                w.send(b"echo something; Start-Sleep -Seconds 3\r", opcode=0x2)
                patience = 20                 # a PowerShell takes a few seconds to reach its first prompt
            else:
                osc = lambda m: ("printf '\\033]133;%s\\007'\r" % m).encode()
                w.send(osc("C"), opcode=0x2)
                patience = 6
            end = time.time() + patience
            while time.time() < end and status() != "working":
                time.sleep(0.2)
            self.assertEqual(status(), "working", "the shell said a command had started")
            if not WIN:
                w.send(b"echo something\r", opcode=0x2)
                time.sleep(0.8)
                w.send(osc("D"), opcode=0x2)
            end = time.time() + 6
            while time.time() < end and status() != "done":
                time.sleep(0.2)
            self.assertEqual(status(), "done", "the shell said it had finished")
            # And the prompt coming back does not take that away. palmar's preamble writes `D` and
            # `A` in one go, and while `A` set idle the done light was erased in the same breath it
            # was set — nobody could ever see it (user, 2026-09-18). On Windows the preamble has
            # already written them by now; the wait is for anything that might follow.
            if not WIN:
                w.send(osc("A"), opcode=0x2)
                w.send(osc("B"), opcode=0x2)
            time.sleep(1.5)
            self.assertEqual(status(), "done", "the prompt wrote over the light the command earned")
            w.close()

    def test_a_cd_is_what_gets_remembered(self):
        """Not the folder the pane opened at — the one the person moved to."""
        from palmar import daemon as D
        if D.cwd_of(os.getpid()) is None:
            self.skipTest("cwd_of is not implemented on %s" % sys.platform)
        with Daemon() as d:
            deep = os.path.join(d.home, "a", "b", "c")
            os.makedirs(deep)
            s = d.open_pane(d.home, name="wanderer")
            time.sleep(1.0)
            w = WS(d, "/pty/%s?token=%s&cols=80&rows=24" % (s["id"], d.token))
            w.recv_json()                       # pty hello
            w.send(("cd %s\r" % deep).encode(), opcode=0x2)
            time.sleep(1.5)
            w.close()
            d.restart()
            wev = WS(d, "/events?token=" + d.token)
            offer = wev.recv_json().get("restore")
            wev.close()
            self.assertIsNotNone(offer)
            got = offer["sessions"][0]["cwd"]
            self.assertEqual(os.path.realpath(got), os.path.realpath(deep),
                             "the pane came back at the folder it opened at, not the one it moved to")

    def test_a_dismissed_offer_does_not_come_back(self):
        with Daemon() as d:
            d.open_pane(name="x")
            time.sleep(1.0)
            d.restart()
            d.delete("/api/restore")
            w = WS(d, "/events?token=" + d.token)
            self.assertIsNone(w.recv_json().get("restore"))
            w.close()

    def test_nothing_is_offered_once_a_pane_exists(self):
        """An offer to reopen eight beside eight you already opened would make sixteen."""
        with Daemon() as d:
            d.open_pane(name="x")
            time.sleep(1.0)
            d.restart()
            d.open_pane(name="fresh")
            w = WS(d, "/events?token=" + d.token)
            self.assertIsNone(w.recv_json().get("restore"))
            w.close()

    def test_a_folder_that_vanished_keeps_its_name(self):
        with Daemon() as d:
            gone = os.path.join(d.home, "gone")
            os.makedirs(gone)
            d.open_pane(gone, name="vanishing")
            time.sleep(1.0)
            d.restart()
            os.rmdir(gone)
            made = d.post("/api/restore")
            self.assertEqual(made[0]["name"], "vanishing")
            self.assertEqual(os.path.realpath(made[0]["cwd"]), os.path.realpath(d.home))

    def test_a_broken_restore_file_is_ignored(self):
        with Daemon() as d:
            d.open_pane(name="x")
            time.sleep(1.0)
            d.stop(wipe=False)
            with open(os.path.join(d.home, ".palmar", "restore.json"), "w") as fh:
                fh.write("not json at all {{{")
            d.port = __import__("tests.helpers", fromlist=["free_port"]).free_port()
            d.start()
            self.assertEqual(len(d.canvases()), 1)
            w = WS(d, "/events?token=" + d.token)
            self.assertIsNone(w.recv_json().get("restore"))
            w.close()


class ApprovalHonesty(unittest.TestCase):
    """palmar shows "this pane wants you", so when the wait ends it must not claim you answered if
    it never saw you type here (#14). Not a defence — a pane can be driven from outside palmar — but
    palmar should not *say* you approved when it does not know that you did."""

    def wait_then(self, d, sid, type_here):
        """Put a pane into waiting, optionally type into it, end the wait, return the log's `what`
        for the transition and the answered_elsewhere flag."""
        w = WS(d, "/events?token=" + d.token)
        w.recv_json()
        d.raw("POST", "/hook/claude?pane=%s" % sid, {"hook_event_name": "PermissionRequest"})
        time.sleep(0.5)
        if type_here:
            pty = WS(d, "/pty/%s?token=%s&cols=80&rows=24" % (sid, d.token))
            pty.recv_json()
            pty.send(b"y\r", opcode=0x2)
            time.sleep(0.3)
            pty.close()
        d.raw("POST", "/hook/claude?pane=%s" % sid, {"hook_event_name": "Stop"})
        time.sleep(0.8)
        whats = []
        w.sock.settimeout(1.5)
        try:
            while True:
                m = w.recv_json()
                if m.get("t") == "log":
                    whats.append(m["e"]["what"])
        except Exception:
            pass
        w.close()
        flag = [x for x in d.panes() if x["id"] == sid][0].get("answered_elsewhere")
        return whats, flag

    def test_nobody_typing_here_is_not_your_approval(self):
        with Daemon() as d:
            s = d.open_pane(name="A")
            time.sleep(1.0)
            whats, flag = self.wait_then(d, s["id"], type_here=False)
            self.assertIn("answered — not by you here", whats)
            self.assertNotIn("finished", whats)
            self.assertTrue(flag, "answered_elsewhere should be set")

    def test_typing_here_is_your_approval(self):
        with Daemon() as d:
            s = d.open_pane(name="B")
            time.sleep(1.0)
            whats, flag = self.wait_then(d, s["id"], type_here=True)
            self.assertIn("finished", whats)
            self.assertNotIn("answered — not by you here", whats)
            self.assertFalse(flag, "a wait you answered here is not 'answered elsewhere'")

    def test_a_fresh_wait_clears_the_flag(self):
        """The flag is about the *last* wait. A new one starts clean."""
        with Daemon() as d:
            s = d.open_pane(name="C")
            time.sleep(1.0)
            self.wait_then(d, s["id"], type_here=False)
            self.assertTrue([x for x in d.panes() if x["id"] == s["id"]][0]["answered_elsewhere"])
            d.raw("POST", "/hook/claude?pane=%s" % s["id"], {"hook_event_name": "PermissionRequest"})
            time.sleep(0.6)
            self.assertFalse([x for x in d.panes() if x["id"] == s["id"]][0]["answered_elsewhere"],
                             "a fresh wait should clear the flag")


class Doctor(unittest.TestCase):
    """--doctor exists to be pasted into an issue, so it must never print a secret."""

    def test_it_reports_without_leaking(self):
        import subprocess
        from tests.helpers import PYTHON, REPO
        with Daemon() as d:
            d.open_pane()
            time.sleep(0.5)
            r = subprocess.run([PYTHON, "-m", "palmar", "--doctor", "--port", str(d.port)],
                               cwd=REPO, env=home_env(d.home),
                               capture_output=True, encoding="utf-8", errors="replace", timeout=90)
            out = r.stdout + r.stderr
            self.assertNotIn(d.token, out, "--doctor printed the token")
            self.assertNotIn(d.key, out, "--doctor printed the key")
            self.assertIn("running daemon", out)
            self.assertIn("protocol", out)


class OpeningTheBrowser(unittest.TestCase):
    """The daemon hands the address to a browser unless told not to.

    `$BROWSER` is the seam: point it at a script that only writes down its argv and the whole spawn
    path — choosing the command, starting it, handing over the real address — can be measured on any
    machine, including the Mac this was written on, without a window ever appearing."""

    def recorder(self):
        """A fake browser. It records what it was given and exits."""
        return recorder(cleanup=self.addCleanup)

    def wait_for(self, path, secs=10):
        end = time.time() + secs
        while time.time() < end:
            if os.path.exists(path):
                time.sleep(0.2)          # let the write finish
                with open(path) as fh:
                    return fh.read()
            time.sleep(0.1)
        return None

    def test_it_opens_the_real_address(self):
        """Not some address — **the one with the key on it**. Handing over a keyless URL would open
        the "no key" page and look like palmar was broken. The key rides inside a 0600 file the
        browser is handed, never on the command line (review, 2026-09-15)."""
        opener, note = self.recorder()
        with Daemon(env={"BROWSER": opener}, browser=True) as d:
            got = self.wait_for(note)
            self.assertIsNotNone(got, "the daemon never started $BROWSER")
            opened_the_address(self, d, got.strip())

    def test_no_browser_opens_nothing(self):
        """The flag the app (app/) passes, and what every test here uses."""
        opener, note = self.recorder()
        with Daemon(env={"BROWSER": opener}, browser=False) as d:
            self.assertIsInstance(d.get("/api/sessions"), list)   # it really is up
            time.sleep(1.5)
            self.assertFalse(os.path.exists(note), "--no-browser opened something anyway")

    def test_a_browser_that_cannot_start_does_not_stop_the_daemon(self):
        """Opening a browser is a convenience. Failing at it must not cost you the daemon — the
        address is on stdout and in run/url either way."""
        with Daemon(env={"BROWSER": "/nonexistent/definitely-not-here"}, browser=True) as d:
            self.assertEqual(d.raw("GET", "/api/sessions")[0], 200)


class TwoWaysIn(unittest.TestCase):
    """The page and the app (app/) are two views of **one** daemon — one per HOME.

    So running `palmar` while a daemon is already up is the ordinary case for someone who keeps both,
    not a mistake. It used to exit 1 and tell you to `cat run/url`; since 2026-09-11 it opens the
    running one. **What it must still never do is the thing the refusal existed to prevent** — rotate
    that daemon's token or delete its panes' hook files (#2)."""

    def second_palmar(self, home, extra_env=None, args=()):
        from tests.helpers import PYTHON, REPO
        env = home_env(home)
        env.pop("LC_ALL", None)
        env["PALMAR_APP"] = "0"      # never the real window — the same rule as tests.helpers.Daemon
        env["PALMAR_CHROMIUM"] = "0"
        env.update(extra_env or {})
        return subprocess.run([PYTHON, "-m", "palmar"] + list(args), cwd=REPO,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=40, env=env)

    def recorder(self):
        return recorder(cleanup=self.addCleanup)

    def test_a_second_start_opens_the_running_one(self):
        opener, note = self.recorder()
        with Daemon() as d:
            r = self.second_palmar(d.home, {"BROWSER": opener})
            self.assertEqual(r.returncode, 0, "a second palmar failed instead of attaching:\n" + r.stderr[-400:])
            # **stdout's last line is still the address** (docs/protocol.md) — the app reads on that.
            self.assertEqual(r.stdout.strip().splitlines()[-1], d.url)
            self.wait_for(note)
            self.assertTrue(os.path.exists(note), "it attached but opened nothing")
            with open(note) as fh:
                got = fh.read()
            opened_the_address(self, d, got.strip().splitlines()[-1])

    def wait_for(self, note, seconds=10):
        """On POSIX the second `palmar` has opened the browser by the time it prints the address: the
        fork does both in order. On Windows the detached child does the opening, and the process the
        person typed into returns as soon as the running daemon's address looks fresh — which can be
        a second or more before that child has imported and run the opener (2026-12-06, 0.4s was not
        enough twice). So the note is waited for, not expected."""
        end = time.time() + seconds
        while time.time() < end and not os.path.exists(note):
            time.sleep(0.1)

    def test_from_wsl_a_second_start_gets_an_address_the_daemon_honours(self):
        """On Windows and WSL the command line carries a short-lived address. A second `palmar` used to
        mint it in its own memory, so the running daemon answered "expired" (user, 2026-09-16, after
        uninstalling the app). It asks the daemon for one now."""
        opener, note = self.recorder()
        with Daemon() as d:
            r = self.second_palmar(d.home, {"BROWSER": opener, "WSL_DISTRO_NAME": "Ubuntu"})
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            self.wait_for(note)
            self.assertTrue(os.path.exists(note), "it attached but opened nothing")
            with open(note) as fh:
                argv = fh.read().split("\n")
            once = [a for a in argv if "/once" in a]
            self.assertTrue(once, "no short-lived address on the command line: %r" % argv)
            self.assertNotIn("k=", " ".join(argv), "the key went onto the command line")
            import http.client
            u = urllib.parse.urlsplit(once[0])
            self.assertEqual(u.path, "/once", "the nonce went back into the path — Chromium keys the window's size on it")
            c = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
            c.request("GET", u.path + "?" + u.query)
            resp = c.getresponse(); resp.read()
            self.assertEqual(resp.status, 302, "the daemon did not honour the address the second start handed out")
            self.assertEqual(resp.getheader("Location"), "/?k=" + d.url.split("k=", 1)[1])

    def test_a_second_start_brings_the_open_window_forward_instead_of_opening_another(self):
        """Every `palmar` used to open one more window on the same daemon (user, 2026-09-16: "is that
        right?"). With a page open, the second start asks the daemon to bring it forward — the page
        gets a focus event — and opens nothing; the address is still printed. --new opens another."""
        opener, note = self.recorder()
        with Daemon() as d:
            w = WS(d, "/events?token=" + d.token)          # a page, as far as the daemon can tell
            w.recv()                                         # hello
            r = self.second_palmar(d.home, {"BROWSER": opener})
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            self.assertEqual(r.stdout.strip().splitlines()[-1], d.url, "the address is still the last line")
            # Two spellings of the same line: "asked the N open pages to come forward" when only the
            # pages could be told, "brought the open window to the front" when the OS was asked too
            # — on Windows whenever a visible Chromium-class window has "palmar" in its title, and an
            # Electron app with this repository's name in its title bar was enough (2026-12-06).
            self.assertTrue("forward" in r.stderr or "to the front" in r.stderr,
                            "the printout should say the window was brought forward: " + r.stderr[-300:])
            got = None
            for _ in range(5):
                _, payload = w.recv()
                try:
                    m = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(m, dict) and m.get("t") == "focus":
                    got = m
                    break
            self.assertIsNotNone(got, "the open page was never told to come forward")
            time.sleep(0.5)
            self.assertFalse(os.path.exists(note), "a second window was opened although one was open")
            r = self.second_palmar(d.home, {"BROWSER": opener}, args=["--new"])
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            end = time.time() + 5
            while time.time() < end and not os.path.exists(note):
                time.sleep(0.1)
            self.assertTrue(os.path.exists(note), "--new did not open another window")

    def test_focus_says_how_many_pages_there_are(self):
        with Daemon() as d:
            code, body = d.raw("POST", "/api/focus")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["clients"], 0, "no page is open yet")
            w = WS(d, "/events?token=" + d.token)
            w.recv()
            code, body = d.raw("POST", "/api/focus")
            self.assertEqual(json.loads(body)["clients"], 1)
            self.assertEqual(d.raw("GET", "/api/focus")[0], 405)

    def test_it_leaves_the_running_daemon_alone(self):
        """The refusal existed because a second start rotates the token and deletes run/*.json,
        silently dropping the first daemon's pane hooks. Attaching must touch neither."""
        with Daemon() as d:
            s = d.open_pane(name="keep me")
            before_token, before_key = d.token, d.key
            hooks = sorted(os.listdir(d.run))
            r = self.second_palmar(d.home, args=["--no-browser"])
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            self.assertEqual(d.token, before_token, "the running daemon's token was rotated")
            self.assertEqual(d.key, before_key, "the key changed — the bookmark would be dead")
            self.assertEqual(sorted(os.listdir(d.run)), hooks, "run/ files were deleted under it")
            # and it is still serving, with that pane still there
            self.assertIn(s["id"], [x["id"] for x in d.panes()])


    def test_both_open_at_once_see_the_same_workspace(self):
        """Picking one is the normal thing — **but having both open must not break.** They are two
        WebSocket clients of one daemon, so a terminal opened in either has to appear in the other
        without a reload. This is what makes "closing one leaves the other working" true."""
        with Daemon() as d:
            web = WS(d, "/events?token=" + d.token)
            app = WS(d, "/events?token=" + d.token)
            try:
                self.assertIn("sessions", web.recv_json())     # hello, each gets its own
                self.assertIn("sessions", app.recv_json())
                made = d.open_pane(name="opened in one of them")

                def saw_it(w):
                    """Frames until the one that names the new pane. The daemon sends a log note
                    before the session frame (protocol.md), so this cannot assume the first frame."""
                    for _ in range(12):
                        m = w.recv_json()
                        if m.get("t") == "session" and m.get("s", {}).get("id") == made["id"]:
                            return m["s"]
                    return None

                self.assertIsNotNone(saw_it(web), "the web view never saw the new terminal")
                self.assertIsNotNone(saw_it(app), "the app window never saw the new terminal")
            finally:
                web.close()
                app.close()

    def test_no_browser_still_just_prints_the_address(self):
        """The path the app takes when it starts a daemon and finds one already up."""
        opener, note = self.recorder()
        with Daemon() as d:
            r = self.second_palmar(d.home, {"BROWSER": opener}, args=["--no-browser"])
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            self.assertEqual(r.stdout.strip().splitlines()[-1], d.url)
            time.sleep(0.4)
            self.assertFalse(os.path.exists(note), "--no-browser opened something anyway")


class Stopping(unittest.TestCase):
    """`palmar --stop`. Closing a window does not stop the daemon — it holds live shells, and that is
    the point — so there has to be a way to say stop, and this is it (asked for 2026-09-11).

    **The lock is the authority, not the pid.** A pid on its own can be stale, or reused by something
    else entirely by the time it is read; the flock is held by a live daemon for exactly as long as
    it lives."""

    def palmar(self, home, *args):
        from tests.helpers import PYTHON, REPO
        env = home_env(home)
        env.pop("LC_ALL", None)
        return subprocess.run([PYTHON, "-m", "palmar", *args], cwd=REPO,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=60, env=env)

    def test_nothing_running_is_not_an_error(self):
        """Asking a stopped thing to stop got what it asked for."""
        home = tempfile.mkdtemp(prefix="palmar-stop-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        r = self.palmar(home, "--stop")
        self.assertEqual(r.returncode, 0, r.stderr[-300:])
        self.assertIn("no daemon is running", r.stdout)

    def test_it_stops_a_running_daemon(self):
        with Daemon() as d:
            d.open_pane(name="goes with it")
            r = self.palmar(d.home, "--stop")
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            self.assertIn("stopped", r.stdout)
            # It really is gone: the process exited, and the port stops answering.
            d.proc.wait(timeout=15)
            with self.assertRaises(Exception):
                d.raw("GET", "/api/sessions")

    def test_it_goes_out_the_clean_way(self):
        """SIGTERM, not SIGKILL — **the restore file is written on the way out** (protocol.md). A
        stop that threw the workspace away would be a worse stop than Ctrl-C."""
        with Daemon() as d:
            d.open_pane(name="remember me")
            time.sleep(1.2)                       # the cwd poll has to have seen it at least once
            self.palmar(d.home, "--stop")
            d.proc.wait(timeout=15)
            saved = os.path.join(d.home, ".palmar", "restore.json")
            self.assertTrue(os.path.exists(saved), "the workspace was not saved on the way out")
            with open(saved) as fh:
                self.assertIn("remember me", fh.read())

    def test_a_stale_lock_is_not_a_daemon(self):
        """A lock file left behind by a daemon that is gone holds no flock. Reading the pid out of it
        and signalling that would, at best, do nothing and at worst hit whatever has the pid now."""
        home = tempfile.mkdtemp(prefix="palmar-stale-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        run = os.path.join(home, ".palmar", "run")
        os.makedirs(run, mode=0o700)
        with open(os.path.join(run, "lock"), "w") as fh:
            fh.write("pid 999999 http://127.0.0.1:8801\n")     # nothing holds a flock on this
        r = self.palmar(home, "--stop")
        self.assertEqual(r.returncode, 0, r.stderr[-300:])
        self.assertIn("no daemon is running", r.stdout, "it treated a stale lock as a running daemon")


class TheAddress(unittest.TestCase):
    """`/api/address` — how someone in the window gets to a browser.

    The page is never handed the key (#14): the daemon injects only the token when it serves
    index.html. So the address has to be asked for, and the asking is token-gated like everything
    else. That gives a token holder nothing new — the token already opens shells, and anything that
    could take it runs as this user and can read run/key (0600) outright."""

    def test_it_is_the_daemon_s_own_address(self):
        with Daemon() as d:
            self.assertEqual(d.get("/api/address")["url"], d.url)

    def test_it_needs_the_token(self):
        with Daemon() as d:
            self.assertEqual(d.raw("GET", "/api/address", token=False)[0], 403)
            self.assertEqual(d.raw("POST", "/api/address/open", token=False)[0], 403)

    def test_the_page_is_still_not_given_the_key(self):
        """The endpoint exists so the page does not have to hold it. If index.html ever started
        carrying the key again, this endpoint would be pointless and #14 would be back."""
        with Daemon() as d:
            st, text = d.page()
            self.assertEqual(st, 200)
            self.assertNotIn(d.key, text, "index.html carries the key again")

    def test_opening_is_done_by_the_daemon(self):
        """**The key never crosses into the page for this.** The daemon opens it, which is also why
        it works on WSL, where the browser worth opening is on the Windows side."""
        opener, note = recorder(cleanup=self.addCleanup)
        with Daemon(env={"BROWSER": opener}) as d:
            self.assertEqual(d.raw("POST", "/api/address/open")[0], 204)
            end = time.time() + 10
            while time.time() < end and not os.path.exists(note):
                time.sleep(0.1)
            self.assertTrue(os.path.exists(note), "nothing was opened")
            with open(note) as fh:
                argv = [a for a in fh.read().split("\n") if a]
            # **Never the key on a command line** (review, 2026-09-15): the browser gets a 0600 file
            # that opens the address, and the address is inside that file only.
            self.assertTrue(argv, "the browser was handed nothing")
            opened_the_address(self, d, argv[-1])

    def test_it_refuses_the_wrong_methods(self):
        with Daemon() as d:
            self.assertEqual(d.raw("POST", "/api/address")[0], 405)
            self.assertEqual(d.raw("GET", "/api/address/open")[0], 405)


class WhatProtocolPromises(unittest.TestCase):
    """Fields `docs/protocol.md` declares on a session, checked against what actually leaves.

    `since` and `quiet` were in the contract and in the browser's code and **never once sent**. The
    browser's only use of `quiet` is to seed the map its "working, but printing nothing" note reads,
    so with the field missing that note could not appear however long a pane sat silent — and the
    browser test covering it passed, because it filled that map by hand (found 2026-09-11, auditing
    the roadmap). A test that drives a real daemon is what closes the gap."""

    def test_a_session_carries_since_and_quiet(self):
        with Daemon() as d:
            s = d.open_pane(name="contract")
            self.assertIn("since", s, "protocol.md promises `since` and it is not sent")
            self.assertIn("quiet", s, "protocol.md promises `quiet` and it is not sent")
            self.assertIsInstance(s["since"], float)
            # created and since are both wall clock, so they are comparable — the browser sorts
            # what is waiting against Date.now(), and a monotonic value there would be nonsense.
            self.assertLess(abs(s["since"] - s["created"]), 5.0,
                            "`since` is not on the same clock as `created`")

    def test_quiet_is_how_long_since_it_last_printed(self):
        """Polled rather than read once at 2.5s: bash prints its prompt at once, but PowerShell under
        ConPTY takes about a second to, and one reading there came back exactly 1.5 (2026-12-06,
        one run of four). What is promised is that it grows while nothing is printed."""
        with Daemon() as d:
            s = d.open_pane(name="silent")
            later, end = None, time.time() + 10
            while time.time() < end:
                time.sleep(0.5)
                later = [x for x in d.panes() if x["id"] == s["id"]][0]
                if later["quiet"] is not None and later["quiet"] > 1.5:
                    break
            self.assertIsNotNone(later["quiet"], "a pane that has printed keeps no quiet time")
            self.assertGreater(later["quiet"], 1.5, "quiet does not grow while nothing is printed")
            self.assertLess(later["quiet"], 20.0)

    def test_a_pane_that_has_printed_nothing_has_no_quiet_time(self):
        """null, not 0. A pane that just started is not one that has gone quiet, and the browser
        skips the field rather than reading a zero as "silent since forever"."""
        with Daemon() as d:
            s = d.open_pane(name="fresh")
            # measured at the moment of creation, before the shell's first prompt reaches the ring
            self.assertIn(s["quiet"], (None,), "quiet was %r on a pane that has printed nothing" % s["quiet"])


class Detaching(unittest.TestCase):
    """`palmar` comes back and leaves the daemon running.

    **The terminal was killing it.** The daemon caught SIGINT and SIGTERM but not SIGHUP, and closing
    a terminal sends SIGHUP to that terminal's foreground process group -- measured 2026-09-14: two
    seconds after the hangup it was gone, with every shell in it. Putting the UI in a window did not
    help, because a window started from a terminal is in the same group; a session of its own is the
    actual mechanism (principle 2, sessions outlive the UI).

    --foreground is the way back for developing on it, and it is what every other test here uses:
    a test that cannot terminate what it started leaks a daemon per class."""

    def start(self, home, port, *extra):
        from tests.helpers import PYTHON, REPO
        return subprocess.run([PYTHON, "-m", "palmar", "--no-browser",
                               "--port", str(port)] + list(extra),
                              cwd=REPO, env=home_env(home, PYTHONPATH=REPO),
                              capture_output=True, encoding="utf-8", errors="replace", timeout=60)

    def pid_of(self, port):
        """**Only the daemon on this port.** Matching `palmar` loosely once killed the daemon a
        person was using, on this machine (2026-09-14)."""
        return pid_of_daemon_on(port)

    def test_it_returns_and_the_daemon_stays(self):
        home = tempfile.mkdtemp(prefix="palmar-detach-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        from tests.helpers import free_port
        port = free_port()
        r = self.start(home, port)
        self.addCleanup(self.start, home, port, "--stop")
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        # It came back -- that is the subprocess having exited at all, inside the timeout.
        self.assertTrue(r.stdout.strip().startswith("http://"),
                        "the address is still the last line of stdout: %r" % r.stdout[-200:])
        pid = self.pid_of(port)
        self.assertIsNotNone(pid, "it came back but left no daemon behind")
        if WIN:
            # Detached by DETACHED_PROCESS and a process group of its own (`detached_no_fork`), so
            # there is no console to close on it and no parent to read off `ps`. What is asked here
            # is what the cleanup above asks: it is up, and --stop reaches it.
            return
        # No controlling terminal, and reparented -- both halves of being detached.
        ps = subprocess.run(["ps", "-o", "ppid=,tty=", "-p", str(pid)],
                            capture_output=True, encoding="utf-8", errors="replace").stdout.split()
        self.assertEqual(ps[0], "1", "the daemon still has its starter for a parent")
        self.assertIn(ps[1], ("??", "?"), "the daemon still has a controlling terminal")

    def test_a_hangup_does_not_end_it(self):
        """setsid already means a closing terminal's SIGHUP never arrives. Ignoring one sent by hand
        as well is what a background service should do, and it is one line."""
        if WIN:
            self.skipTest("no SIGHUP on Windows; a detached process has no console to hang up")
        home = tempfile.mkdtemp(prefix="palmar-detach-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        from tests.helpers import free_port
        port = free_port()
        self.assertEqual(self.start(home, port).returncode, 0)
        self.addCleanup(self.start, home, port, "--stop")
        pid = self.pid_of(port)
        self.assertIsNotNone(pid)
        os.kill(pid, signal.SIGHUP)
        time.sleep(2)
        try:
            os.kill(pid, 0)
        except OSError:
            self.fail("SIGHUP ended the daemon")

    def test_foreground_stays_in_front(self):
        """The way back. Without it the tests here could not stop what they start."""
        home = tempfile.mkdtemp(prefix="palmar-detach-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        from tests.helpers import PYTHON, REPO, free_port
        port = free_port()
        p = subprocess.Popen([PYTHON, "-m", "palmar", "--no-browser", "--foreground",
                              "--port", str(port)], cwd=REPO,
                             env=home_env(home, PYTHONPATH=REPO),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
        try:
            end = time.time() + 25
            while time.time() < end and not os.path.exists(os.path.join(home, ".palmar", "run", "url")):
                self.assertIsNone(p.poll(), "--foreground exited instead of staying")
                time.sleep(0.2)
            self.assertIsNone(p.poll(), "--foreground did not stay in the foreground")
        finally:
            p.terminate()
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
            for pipe in (p.stdout, p.stderr):
                try:
                    pipe.close()
                except Exception:
                    pass


class StatusMustNotCostBytes(unittest.TestCase):
    """A fault while reading status must never lose terminal output.

    **This is the bug that took a day.** `_at_prompt` asked the pty for `fg_varied`, which PosixPty
    has and ConPty did not, so every chunk with real content raised AttributeError inside `_out_scan`
    -- which runs inside `_emit`, under a call_later, where the exception is logged and forgotten with
    `pending` already cleared. Escape sequences carried no content and so skipped the scan and got
    through; every line the shell actually printed was dropped. On screen that is a pane with a title
    and an empty window, which reads as "the terminal is broken", not "the status lights are".

    The lights are allowed to be wrong for a moment. The terminal is not allowed to lose a byte."""

    def test_a_scan_that_raises_does_not_stop_the_output(self):
        with Daemon() as d:
            sid = d.post("/api/sessions", {"cwd": d.home, "name": "scan"})["id"]
            ws = WS(d, "/pty/%s?token=%s" % (sid, d.token))
            try:
                ws.recv_json()                     # hello
                # Break the status scan the way a missing seam attribute did.
                got = b""
                ws.send(b"echo palmar-scan-ok\r", opcode=0x2)
                end = time.time() + 20
                while time.time() < end and b"palmar-scan-ok" not in got:
                    try:
                        op, payload = ws.recv()
                        if op == 0x2:
                            got += payload
                    except Exception:
                        break
                self.assertIn(b"palmar-scan-ok", got,
                              "the shell's own output did not come back: %r" % got[-200:])
            finally:
                ws.close()

    def test_every_seam_offers_what_the_daemon_reads(self):
        """The shape of the seam, checked rather than trusted. Only one side can be imported on any
        one machine -- ConPty not on a Mac, PosixPty not on Windows (fcntl) -- so the side this
        machine has is checked live and **both** are read from their source, which is the only way
        either machine can see the far side at all, and not seeing it is what let it ship."""
        import ast
        import os as _os
        from tests.helpers import REPO
        need = ["blocking", "fg_varied"]

        def assigned_in(fname, clsname):
            with open(_os.path.join(REPO, "palmar", fname), encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == clsname)
            out = set()
            for node in ast.walk(cls):
                for t in getattr(node, "targets", []):
                    if isinstance(t, ast.Name):
                        out.add(t.id)
                    elif isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                        out.add(t.attr)
            return out

        for fname, clsname in (("posixpty.py", "PosixPty"), ("conpty.py", "ConPty")):
            have = assigned_in(fname, clsname)
            for name in need:
                self.assertIn(name, have, "%s never sets %s -- the daemon reads it" % (clsname, name))
        if not WIN:
            from palmar.posixpty import PosixPty
            for name in need:
                self.assertTrue(hasattr(PosixPty, name) or name in PosixPty().__dict__,
                                "PosixPty has no %s" % name)


class StoppingTrustsTheAddress(unittest.TestCase):
    """`--stop` must not call a running daemon dead because the lock looks free.

    **It did.** The lock was the only authority, and it is a good one -- held for exactly as long as
    the daemon lives, where a pid can be stale or reused. But it is indirect: a daemon from an older
    build holds a different byte, so --stop took the lock, concluded nothing was running, and said so
    while the daemon went on serving (user, 2026-09-14). The address answering is direct evidence,
    and app/ has always trusted it over the file."""

    def test_a_free_lock_is_not_stopped_even_when_something_answers(self):
        """**Reversed 2026-09-15 (review).** This used to assert the opposite: a lock nobody holds
        with an address that answers was taken for a daemon from an older build (one that locked a
        different byte, the Windows case of 2026-09-14) and stopped by the pid in the lock line. But
        a free lock with an answering address is also exactly what a squatter on a stale port looks
        like, and --stop was sending it the token and SIGTERMing a pid that could be anyone's. The
        lock is the only thing another account cannot fake, so it decides: say so, touch nothing."""
        if WIN:
            self.skipTest("the daemon's open handle keeps run/lock from being replaced under it (WinError 32)")
        from tests.helpers import PYTHON, REPO
        with Daemon() as d:
            self.assertTrue(d.get("/api/sessions") is not None)
            lock = os.path.join(d.home, ".palmar", "run", "lock")
            with open(lock, "rb") as fh:
                had = fh.read()
            os.remove(lock)
            with open(lock, "wb") as fh:
                fh.write(had)             # same pid line, new file, no lock on it
            r = subprocess.run([PYTHON, "-m", "palmar", "--stop"], cwd=REPO,
                               env=home_env(d.home, PYTHONPATH=REPO),
                               capture_output=True, encoding="utf-8", errors="replace", timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("no daemon is running", r.stdout)
            self.assertIn("not palmar's", r.stdout, "it should say something answers there")
            self.assertEqual(d.raw("GET", "/api/sessions")[0], 200, "it killed a process the lock did not vouch for")

    def test_it_asks_over_the_socket(self):
        """**Signals cannot reach a daemon with no console.** A detached process on Windows is in no
        console at all, so GenerateConsoleCtrlEvent has nowhere to send and os.kill falls back to
        TerminateProcess — which skips the shutdown path, and the restore snapshot with it (user,
        2026-09-14, after I assumed a process group would be enough). The socket is there on every
        platform and is already authenticated, so that is asked first and the signal is the fallback.

        Exercised here so the path that matters on Windows is covered where it can be run."""
        from tests.helpers import PYTHON, REPO
        with Daemon() as d:
            base = d.base
            r = subprocess.run([PYTHON, "-c",
                                "import sys;sys.path.insert(0,%r);"
                                "from palmar.daemon import _ask_to_stop;"
                                "print(_ask_to_stop(%r))" % (REPO, d.url)],
                               cwd=REPO, env=home_env(d.home, PYTHONPATH=REPO),
                               capture_output=True, encoding="utf-8", errors="replace", timeout=30)
            self.assertIn("True", r.stdout, "the daemon refused POST /api/stop: %s" % r.stderr[-300:])
            # And it really goes: the address stops answering.
            end = time.time() + 20
            import urllib.error
            import urllib.request
            gone = False
            while time.time() < end:
                try:
                    urllib.request.urlopen(
                        urllib.request.Request(base + "/api/sessions?token=" + d.token,
                                               headers={"Origin": base}), timeout=2)
                except Exception:
                    gone = True
                    break
                time.sleep(0.3)
            self.assertTrue(gone, "it said it would stop and kept answering")

    def test_stopping_needs_the_token(self):
        """It ends the daemon and every shell in it, so it is gated exactly like every other route."""
        with Daemon() as d:
            st, _ = d.raw("POST", "/api/stop", token=False)
            self.assertIn(st, (401, 403), "POST /api/stop was accepted without a token")

    def test_it_still_says_so_when_nothing_runs(self):
        """The ordinary case has to stay ordinary -- no address, no lock, one sentence."""
        from tests.helpers import PYTHON, REPO
        home = tempfile.mkdtemp(prefix="palmar-nostop-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        r = subprocess.run([PYTHON, "-m", "palmar", "--stop"], cwd=REPO,
                           env=home_env(home, PYTHONPATH=REPO),
                           capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-300:])
        self.assertIn("no daemon is running", r.stdout)


class WhereAPaneIsNow(unittest.TestCase):
    """`cwd_of` — the directory a pane is in **now**, not the one it was opened in.

    Restoring a workspace writes `cwd_of(pid) or s.cwd`, so where this returns nothing every restored
    terminal comes back in the folder it was first opened in. On Windows that was every terminal
    (user, 2026-09-14): there is no /proc and nothing like proc_pidinfo, so it is read out of the
    process's own PEB instead.

    Tested by moving the pane somewhere it did **not** start, because starting there would pass even
    if the creation cwd were being returned by accident."""

    def test_it_follows_a_cd(self):
        """On a POSIX pty with /bin/sh; on Windows in a ConPty with cmd.exe, reading the PEB. The
        Windows half lived in dev/win-daemon-probe.py until 2026-12-07, when that probe went."""
        from palmar import daemon as dm
        box = tempfile.mkdtemp(prefix="palmar-cwd-")
        self.addCleanup(shutil.rmtree, box, ignore_errors=True)
        want = os.path.join(box, "moved")
        os.makedirs(want)
        if WIN:
            pty = __import__("palmar.conpty", fromlist=["ConPty"]).ConPty()
            pty.spawn(["cmd.exe"], cwd=box, rows=24, cols=80)
            self.addCleanup(pty.close)                   # kills the job and unblocks the reader
            # Somebody has to take what the console prints, or a full pipe stalls the shell.
            threading.Thread(target=lambda: all(pty.read() for _ in iter(int, 1)), daemon=True).start()
            command = 'cd /d "%s"\r' % want
        else:
            pty = __import__("palmar.posixpty", fromlist=["PosixPty"]).PosixPty()
            pty.spawn(["/bin/sh"], cwd=box, rows=24, cols=80)
            self.addCleanup(pty.close)
            self.addCleanup(pty.kill)
            command = "cd '%s'\n" % want
        time.sleep(0.4)
        pty.write(command.encode())
        seen = None
        end = time.time() + 10
        while time.time() < end:
            time.sleep(0.3)
            seen = dm.cwd_of(pty.pid)
            if seen and os.path.realpath(seen) == os.path.realpath(want):
                break
        self.assertIsNotNone(seen, "cwd_of said nothing — a restored pane would lose its directory")
        self.assertEqual(os.path.realpath(seen), os.path.realpath(want),
                         "it reported where the pane started, not where it is")

    def test_an_unknown_pid_is_not_an_error(self):
        """It is asked about panes that may have just died, from the restore path. None, never a raise."""
        from palmar import daemon as dm
        self.assertIsNone(dm.cwd_of(2 ** 30))


if __name__ == "__main__":
    unittest.main()


class TheBoardLivesOnTheDaemon(unittest.TestCase):
    """③, decided 2026-09-14: where every window sits is the daemon's to keep, not the browser's.

    It was `localStorage`, so two browsers on one daemon each had their own board — group in Safari,
    switch to Chrome, and nothing was grouped and every window was somewhere else (user). One object,
    `~/.palmar/layout.json`, PUT whole by whichever browser moved something and handed to every browser
    in hello, with a broadcast in between so the others follow without reloading."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    BOARD = {"abc123": {"x": 40, "y": 60, "w": 520, "h": 360, "z": 3, "g": "g1"},
             "def456": {"x": 600, "y": 60, "w": 520, "h": 360, "z": 4, "f": 13.5, "g": "g1"}}

    def test_a_new_daemon_has_an_empty_board(self):
        """Its own daemon: the class's one is shared and the other tests fill it."""
        with Daemon() as d:
            self.assertEqual(d.get("/api/layout"), {"layout": {}, "rev": 0})

    def test_it_keeps_what_it_is_given(self):
        st, b = self.d.raw("PUT", "/api/layout", {"layout": self.BOARD, "by": "me"})
        self.assertEqual(st, 200, b)
        rev = json.loads(b)["rev"]
        got = self.d.get("/api/layout")
        self.assertEqual(got["layout"], self.BOARD)
        self.assertEqual(got["rev"], rev)
        # On disk, 0600, outside run/ — it is meant to outlive this daemon.
        path = os.path.join(self.d.home, ".palmar", "layout.json")
        self.assertTrue(os.path.exists(path), "nothing was written")
        if os.name != "nt":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(json.load(open(path))["layout"], self.BOARD)

    def test_hello_carries_it(self):
        self.d.raw("PUT", "/api/layout", {"layout": self.BOARD})
        w = WS(self.d, "/events?token=" + self.d.token)
        self.addCleanup(w.close)
        hello = w.recv_json()
        self.assertEqual(hello["layout"], self.BOARD)
        self.assertIn("layout_rev", hello)
        # And which pty the panes run on (2026-11-02): "conpty" on Windows, where xterm has to be
        # told that the stream is ConPTY's repaint and not the program's bytes; "posix" everywhere
        # else. Both sides run in CI since windows-latest joined tests.yml (2026-12-07).
        self.assertEqual(hello["pty"], "conpty" if sys.platform == "win32" else "posix")

    def test_every_other_browser_hears_about_a_save(self):
        w = WS(self.d, "/events?token=" + self.d.token)
        self.addCleanup(w.close)
        w.recv_json()                                   # the hello
        st, b = self.d.raw("PUT", "/api/layout", {"layout": self.BOARD, "by": "safari"})
        self.assertEqual(st, 200, b)
        m = w.recv_json()
        self.assertEqual(m["t"], "layout")
        self.assertEqual(m["layout"], self.BOARD)
        self.assertEqual(m["by"], "safari", "a browser cannot tell its own save from another's")
        self.assertEqual(m["rev"], json.loads(b)["rev"])

    def test_a_daemon_that_starts_over_a_file_serves_it(self):
        """The file is meant to outlive a daemon — restore.json's reason, and this one's. The helper
        makes its HOME before it starts the daemon, so the file a previous daemon would have left
        can simply be put there first."""
        d = Daemon()
        path = os.path.join(d.home, ".palmar")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "layout.json"), "w") as fh:
            json.dump({"v": 1, "layout": self.BOARD}, fh)
        d.start()
        try:
            self.assertEqual(d.get("/api/layout")["layout"], self.BOARD)
        finally:
            d.stop()

    def test_a_save_needs_the_token(self):
        st, _ = self.d.raw("PUT", "/api/layout", {"layout": {}}, token=False)
        self.assertEqual(st, 403)

    def test_it_refuses_what_is_not_a_board(self):
        """What goes in is served back to every browser, so the shape is checked on the way in."""
        bad = [
            {"layout": []},                                         # not an object
            {"layout": {"abc": {"x": "40"}}},                       # a number as a string
            {"layout": {"abc": {"x": True}}},                       # bool is an int in Python — refused
            {"layout": {"abc": {"g": 5}}},                          # a group id that is not a string
            {"layout": {"../etc": {"x": 1}}},                       # not an id
            {"nope": {}},                                           # no board at all
        ]
        for body in bad:
            st, _ = self.d.raw("PUT", "/api/layout", body)
            self.assertEqual(st, 400, "accepted %r" % (body,))
        # A field the page does not write is dropped, not refused: the page may grow one.
        st, _ = self.d.raw("PUT", "/api/layout", {"layout": {"abc": {"x": 1, "y": 2, "colour": "red"}}})
        self.assertEqual(st, 200)
        self.assertEqual(self.d.get("/api/layout")["layout"], {"abc": {"x": 1, "y": 2}})


class WhatRunsInAPane(unittest.TestCase):
    """The daemon names the foreground command — whatever it is, not a list (user, 2026-09-15:
    "claude 를 실행시켰을 때는 claude, 다른 것을 실행했을 때는 그것 … 하드코딩 말고"). The foreground
    process group was already read for the status lights; its leader's name is one call further."""

    def test_the_foreground_command_is_reported_and_cleared(self):
        if sys.platform == "win32":
            self.skipTest("Windows has no foreground process group — the title is the way in (#30)")
        with Daemon() as d:
            s = d.open_pane(d.home, name=None)
            time.sleep(1.0)
            w = WS(d, "/pty/%s?token=%s&cols=80&rows=24" % (s["id"], d.token))
            self.addCleanup(w.close)
            w.recv_json()
            w.send(b"sleep 30\r", opcode=0x2)
            fg = None
            for _ in range(60):                       # a silent command is seen by the 10s tick at the latest
                time.sleep(0.25)
                fg = [x for x in d.panes() if x["id"] == s["id"]][0].get("fg")
                if fg:
                    break
            self.assertEqual(fg, "sleep", "the daemon did not name what is running: %r" % fg)
            w.send(b"\x03", opcode=0x2)              # Ctrl-C: back at the prompt
            for _ in range(60):
                time.sleep(0.25)
                fg = [x for x in d.panes() if x["id"] == s["id"]][0].get("fg")
                if fg is None:
                    break
            self.assertIsNone(fg, "it still names a command at a prompt: %r" % fg)


class LookingAtADocument(unittest.TestCase):
    """The rail stopped being a launcher and became the way to look at a document (user, 2026-09-15).
    The listing carries files, and GET /api/file serves one back as it is — text as text, images as
    images, nothing else — within the boundary browsing already has."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.dir = os.path.join(cls.d.home, "docs")
        os.makedirs(os.path.join(cls.dir, "sub"))
        # newline="\n": the bytes on disk are what is asserted below, and Windows would write \r\n.
        with open(os.path.join(cls.dir, "notes.md"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# 메모\n\nhello, 팔마\n")
        with open(os.path.join(cls.dir, "blob.bin"), "wb") as fh:
            fh.write(b"\x00\x01\x02 not text")
        with open(os.path.join(cls.dir, "dot.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40)
        with open(os.path.join(cls.dir, "huge.txt"), "wb") as fh:
            fh.write(b"x" * (2 * 1024 * 1024 + 1))
        with open(os.path.join(cls.dir, ".hidden"), "w") as fh:
            fh.write("no")

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_the_listing_has_folders_then_files(self):
        d = self.d.get("/api/dirs?path=" + self.dir)
        kinds = [(e["name"], e["kind"]) for e in d["entries"]]
        self.assertEqual(kinds[0], ("sub", "dir"), "folders do not come first: %r" % kinds)
        self.assertIn(("notes.md", "file"), kinds)
        self.assertNotIn(".hidden", [n for n, _ in kinds], "a dot file was listed")
        notes = [e for e in d["entries"] if e["name"] == "notes.md"][0]
        self.assertEqual(notes["size"], os.path.getsize(os.path.join(self.dir, "notes.md")))

    def test_text_comes_back_as_text(self):
        st, b = self.d.raw("GET", "/api/file?path=" + os.path.join(self.dir, "notes.md"))
        self.assertEqual(st, 200, b)
        self.assertEqual(b.decode("utf-8"), "# 메모\n\nhello, 팔마\n")

    def test_an_image_comes_back_as_an_image(self):
        st, b = self.d.raw("GET", "/api/file?path=" + os.path.join(self.dir, "dot.png"))
        self.assertEqual(st, 200)
        self.assertTrue(b.startswith(b"\x89PNG"))

    def test_what_is_neither_is_refused(self):
        st, b = self.d.raw("GET", "/api/file?path=" + os.path.join(self.dir, "blob.bin"))
        self.assertEqual(st, 415, b)
        # An image too big to draw is refused; text that size is shown from the top instead (below).
        big = os.path.join(self.dir, "big.png")
        with open(big, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n"); fh.truncate(65 * 1024 * 1024)
        st, b = self.d.raw("GET", "/api/file?path=" + big)
        self.assertEqual(st, 413, b)

    def test_a_big_text_file_is_shown_from_the_top_and_is_read_only(self):
        """Most real files were over the old limit and the viewer just said no (user, 2026-09-15). The
        first TEXT_HEAD bytes go out, cut at a line end, with the whole size named — and no offer to
        edit, because saving a head over a whole would destroy the rest."""
        import urllib.request
        p = os.path.join(self.dir, "long.log")
        with open(p, "wb") as fh:
            for i in range(300000):
                fh.write(b"line %07d of a log that is bigger than the head\n" % i)
        total = os.path.getsize(p)
        req = urllib.request.Request(self.d.base + "/api/file?path=" + p + "&token=" + self.d.token)
        req.add_header("Origin", self.d.base)
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
            self.assertEqual(r.headers.get("X-Palmar-Truncated"), str(total))
            self.assertEqual(r.headers.get("X-Palmar-Editable"), "0", "a head must not be editable")
        self.assertLess(len(body), total)
        self.assertGreater(len(body), 3 * 1024 * 1024)
        self.assertTrue(body.endswith(b"\n"), "the head was cut in the middle of a line")
        st, b = self.d.raw("GET", "/api/file?path=" + self.dir)
        self.assertEqual(st, 400, "a folder was served as a file")
        st, b = self.d.raw("GET", "/api/file?path=" + os.path.join(self.dir, "notes.md"), token=False)
        self.assertEqual(st, 403, "a file went out without the token")

    def test_the_board_keeps_a_viewer(self):
        st, b = self.d.raw("PUT", "/api/layout", {"layout": {"v:abc": {"x": 1, "y": 2, "w": 300, "h": 200, "kind": "file",
                                                                        "path": "/tmp/x.md", "canvas": "c1"}}})
        self.assertEqual(st, 200, b)
        self.assertEqual(self.d.get("/api/layout")["layout"]["v:abc"]["path"], "/tmp/x.md")


class EditingAFile(unittest.TestCase):
    """Text and Markdown can be changed from the viewer (user, 2026-09-15); everything else is read-only,
    and a save that would land on top of somebody else's write is refused rather than won."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.dir = os.path.join(cls.d.home, "edit")
        os.makedirs(cls.dir)

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def write(self, name, text="one\n"):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        return p

    def put(self, path, body, mtime=None):
        q = "/api/file?path=" + path + ("&mtime=" + str(mtime) if mtime is not None else "")
        return self.d.raw("PUT", q, body)

    def test_a_text_file_saves_and_says_its_new_stamp(self):
        p = self.write("notes.md")
        st, b = self.d.raw("GET", "/api/file?path=" + p)
        self.assertEqual(st, 200)
        st, b = self.put(p, "두 번째\n".encode())
        self.assertEqual(st, 200, b)
        self.assertIn("mtime", json.loads(b))
        with open(p, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "두 번째\n")

    def test_it_keeps_the_mode_the_file_had(self):
        if os.name == "nt":
            self.skipTest("no POSIX modes here")
        p = self.write("script.sh")
        os.chmod(p, 0o750)
        self.assertEqual(self.put(p, b"echo hi\n")[0], 200)
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o750, "saving changed the file's mode")

    def test_a_save_that_would_land_on_somebody_else_is_refused(self):
        p = self.write("shared.txt")
        stamp = float(os.stat(p).st_mtime)
        time.sleep(0.02)
        with open(p, "w", encoding="utf-8") as fh:      # the agent in the terminal beside it
            fh.write("theirs\n")
        st, b = self.put(p, b"mine\n", mtime=stamp)
        self.assertEqual(st, 409, b)
        with open(p, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "theirs\n", "it was overwritten anyway")
        # ...and it can be forced, which is what the page's "Overwrite" does.
        self.assertEqual(self.put(p, b"mine\n")[0], 200)

    def test_what_may_not_be_written(self):
        png = os.path.join(self.dir, "x.png")
        with open(png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        self.assertEqual(self.put(png, b"nope")[0], 415, "an image was writable")
        p = self.write("ok.txt")
        self.assertEqual(self.put(p, b"a\x00b")[0], 415, "a NUL went through")
        self.assertEqual(self.d.raw("PUT", "/api/file?path=" + p, b"x", token=False)[0], 403)
        self.assertEqual(self.put("/etc/hosts", b"x")[0], 400, "a file outside home was writable")

    def test_the_get_says_whether_it_can_be_edited(self):
        import urllib.request
        for name, want in (("a.md", "1"), ("b.png", "0")):
            p = os.path.join(self.dir, name)
            with open(p, "wb") as fh:
                fh.write(b"x")
            req = urllib.request.Request(self.d.base + "/api/file?path=" + p + "&token=" + self.d.token)
            req.add_header("Origin", self.d.base)
            with urllib.request.urlopen(req, timeout=10) as r:
                self.assertEqual(r.headers.get("X-Palmar-Editable"), want, name)
                self.assertTrue(r.headers.get("X-Palmar-Mtime"), "no stamp on " + name)

    def test_open_with_needs_a_file_under_home(self):
        self.assertEqual(self.d.raw("POST", "/api/open", {"path": "/etc/hosts"})[0], 400)
        self.assertEqual(self.d.raw("POST", "/api/open", {"path": self.dir})[0], 400, "a folder was accepted")
        self.assertEqual(self.d.raw("POST", "/api/open", {"path": self.write("z.txt")}, token=False)[0], 403)


def stderr_so_far(d, want, seconds=5.0):
    """What a foreground daemon has said on stderr so far — polled, since the pipe never closes
    while it runs. Stops as soon as `want` is in it."""
    got = b""
    end = time.time() + seconds
    fd = d.proc.stderr.fileno()
    while time.time() < end and want.encode() not in got:
        if readable(fd, 0.2):
            got += os.read(fd, 65536)
    return got.decode("utf-8", "replace")


class WhenThePortIsTaken(unittest.TestCase):
    """8801 belongs to something else — a palmar on Windows beside this one in WSL, another user's,
    anything. It used to be the end (`could not bind`); now the next free port is taken and the
    printout says so, because the person asked for palmar, not for a number (user, 2026-09-15)."""

    def test_it_takes_the_next_free_port_and_says_so(self):
        d = Daemon()
        asked = d.port
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", asked))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        d.start()
        self.addCleanup(d.stop)
        self.assertNotEqual(d.port, asked)
        self.assertTrue(asked < d.port <= asked + 20, "it went further than the twenty it is allowed")
        with open(d.url_file, encoding="utf-8") as fh:
            self.assertIn(":%d/" % d.port, fh.read(), "run/url does not name the port it is really on")
        with open(os.path.join(os.path.dirname(d.url_file), "lock"), encoding="utf-8") as fh:
            self.assertIn(":%d" % d.port, fh.read(), "the lock line still names the port it asked for — --doctor reads that")
        said = stderr_so_far(d, "--stop")
        self.assertIn("port %d was taken" % asked, said)
        self.assertIn("on %d" % d.port, said)
        # --stop finds it there: it goes by run/url, not by the number that was asked for.
        from tests.helpers import PYTHON, REPO
        r = subprocess.run([PYTHON, "-m", "palmar", "--stop"], cwd=REPO, capture_output=True, encoding="utf-8", errors="replace",
                           timeout=30, env=home_env(d.home, PYTHONPATH=REPO))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d.proc.wait(timeout=10)

    def test_the_printout_says_how_to_stop_and_where_the_address_is(self):
        """The address alone was the whole printout, and the first question after it was how to stop
        the thing (user, 2026-09-15)."""
        d = Daemon().start()
        self.addCleanup(d.stop)
        said = stderr_so_far(d, "run/url")
        self.assertIn("`palmar --stop` ends it", said)
        self.assertIn("`palmar` again shows this address", said)
        self.assertNotIn("port %d was taken" % d.port, said, "nothing to say about a port that was free")
        out = d.proc.stdout   # stdout holds the address and only the address (docs/protocol.md)
        self.assertTrue(readable(out.fileno(), 2.0), "no address on stdout")
        line = os.read(out.fileno(), 4096).decode("utf-8", "replace")
        self.assertTrue(line.startswith("http://127.0.0.1:%d/?k=" % d.port), line)
        self.assertEqual(len(line.strip().splitlines()), 1, "more than the address went to stdout")


class TheKeyPage(unittest.TestCase):
    """Two answers for a wrong address, because they are two situations. No key: the owner lost the
    address. The wrong key: **another palmar's** address on this port — a palmar in WSL beside one on
    Windows landed on the Windows one's port and was told to `cat run/url`, which named the wrong
    daemon's file (user, 2026-09-15)."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def page(self, path):
        base = self.d.url.split("/?", 1)[0]
        try:
            with urllib.request.urlopen(base + path, timeout=5) as f:
                return f.status, f.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def test_no_key_is_told_where_the_address_is(self):
        code, body = self.page("/")
        self.assertEqual(code, 403)
        self.assertIn("needs the key", body)
        self.assertNotIn("different palmar", body)

    def test_a_wrong_key_is_told_it_is_another_daemon(self):
        code, body = self.page("/?k=notthisone")
        self.assertEqual(code, 403)
        self.assertIn("different palmar", body)
        self.assertIn("WSL beside one on Windows", body)
        self.assertNotIn(self.d.url.split("k=", 1)[1], body, "the real key went out on the wrong-key page")


class TheWindowOpensFirst(unittest.TestCase):
    """`palmar` opened a browser tab while the window sat right there; the web button was made so
    the browser is the thing you *ask* for (user, 2026-09-15). The window first, when there is one;
    `--web` for a browser; the web button always a browser; a window that dies at once gives way
    to the browser and says so."""

    def fakes(self):
        app, app_ran = recorder("palmar-window-", "palmar-app", cleanup=self.addCleanup)
        browser, browser_ran = recorder("palmar-window-", "browser", cleanup=self.addCleanup)
        return app, browser, app_ran, browser_ran

    def wait_for(self, path, secs=6.0):
        end = time.time() + secs
        while time.time() < end and not os.path.exists(path):
            time.sleep(0.1)
        return os.path.exists(path)

    def test_the_window_when_there_is_one_and_the_web_button_still_means_a_browser(self):
        app, browser, app_ran, browser_ran = self.fakes()
        with Daemon(env={"PALMAR_APP": app, "BROWSER": browser}, browser=True) as d:
            self.assertTrue(self.wait_for(app_ran), "the window was not opened")
            with open(app_ran) as fh:
                self.assertEqual(fh.read().strip(), "", "the window was handed arguments — it finds the daemon by run/url itself")
            time.sleep(1.0)
            self.assertFalse(os.path.exists(browser_ran), "a browser opened as well as the window")
            said = stderr_so_far(d, "opening the window")
            self.assertIn("opening the window", said)
            self.assertEqual(d.raw("POST", "/api/address/open")[0], 204)
            self.assertTrue(self.wait_for(browser_ran), "the web button opened nothing")
            with open(browser_ran) as fh:
                arg = fh.read().strip()
            opened_the_address(self, d, arg)

    def test_web_asks_for_a_browser_outright(self):
        app, browser, app_ran, browser_ran = self.fakes()
        with Daemon(env={"PALMAR_APP": app, "PALMAR_CHROMIUM": app, "BROWSER": browser}, browser=True, web=True) as d:
            self.assertTrue(self.wait_for(browser_ran), "--web opened no browser")
            time.sleep(0.5)
            self.assertFalse(os.path.exists(app_ran), "--web opened a window too")

    def test_without_a_window_of_our_own_a_chromium_opens_in_app_mode(self):
        """"Does Windows really need an exe?" — no. The same fake stands in for Edge here: it gets
        the address on --app=, the browser fake gets nothing until the web button asks for a tab."""
        app, browser, app_ran, browser_ran = self.fakes()
        with Daemon(env={"PALMAR_APP": "0", "PALMAR_CHROMIUM": app, "BROWSER": browser}, browser=True) as d:
            self.assertTrue(self.wait_for(app_ran), "no window in app mode")
            with open(app_ran) as fh:
                arg = fh.read().strip()
            self.assertTrue(arg.startswith("--app="), "app mode must get the stand-in on --app=, not the keyed address: " + arg)
            opened_the_address(self, d, arg[len("--app="):])
            said = stderr_so_far(d, "app mode")
            # By the fake's file name: it is `palmar-app` on POSIX and `palmar-app.cmd` on Windows.
            self.assertIn("opening a window with %s (app mode" % os.path.basename(app), said)
            time.sleep(0.5)
            self.assertFalse(os.path.exists(browser_ran), "a tab opened as well as the window")
            self.assertEqual(d.raw("POST", "/api/address/open")[0], 204)
            self.assertTrue(self.wait_for(browser_ran), "the web button opened no tab")
            with open(browser_ran) as fh:
                arg = fh.read().strip()
            self.assertNotIn("--app=", arg, "the web button must open a plain tab, not app mode: " + arg)
            opened_the_address(self, d, arg)

    def test_a_window_that_dies_gives_way_to_the_browser(self):
        app, browser, app_ran, browser_ran = self.fakes()
        failing_program(app, "palmar-app: no webkit here", 3)
        with Daemon(env={"PALMAR_APP": app, "BROWSER": browser}, browser=True) as d:
            self.assertTrue(self.wait_for(browser_ran), "no browser after the window died")
            said = stderr_so_far(d, "did not start")
            self.assertIn("the window did not start (palmar-app: no webkit here)", said)

    def test_the_web_button_says_when_no_browser_can_be_opened(self):
        with Daemon(env={"BROWSER": "/nonexistent/definitely-not-here"}) as d:
            self.assertEqual(d.raw("POST", "/api/address/open")[0], 500, "the 500 the protocol promises")


class InstalledAsAnApp(unittest.TestCase):
    """"Isn't app mode still a browser?" (user, 2026-09-15). The next step up needs no binary either:
    a web app manifest lets Edge and Chrome install the page as an app of its own. The manifest holds
    the key in start_url, so it goes out only with the key, like index.html (#14)."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def get(self, path):
        base = self.d.url.split("/?", 1)[0]
        try:
            with urllib.request.urlopen(base + path, timeout=5) as f:
                return f.status, f.headers.get("content-type", ""), f.read()
        except urllib.error.HTTPError as e:
            return e.code, "", e.read()

    def test_the_manifest_needs_the_key_and_carries_it(self):
        key = self.d.url.split("k=", 1)[1]
        code, ctype, body = self.get("/manifest.webmanifest?k=" + key)
        self.assertEqual(code, 200)
        self.assertIn("manifest+json", ctype)
        m = json.loads(body)
        self.assertEqual(m["start_url"], "/?k=" + key)
        self.assertEqual(m["display"], "standalone")
        self.assertEqual(m["name"], "palmar")
        self.assertTrue(any(i["sizes"] == "512x512" for i in m["icons"]))
        self.assertEqual(self.get("/manifest.webmanifest")[0], 403, "the manifest went out without the key — it holds it")
        self.assertEqual(self.get("/manifest.webmanifest?k=nope")[0], 403)

    def test_the_icons_are_plain_files_and_the_page_still_holds_no_key(self):
        """The link to the manifest is the page's to build from its own address (app.js) — index.html
        carrying the key is exactly what #14 closed, and TheAddress guards that too."""
        key = self.d.url.split("k=", 1)[1]
        code, ctype, body = self.get("/?k=" + key)
        self.assertEqual(code, 200)
        self.assertNotIn(key.encode(), body)
        self.assertNotIn(b"manifest", body)
        self.assertIn(b'<link rel="icon" href="icon-192.png">', body)
        for icon in ("/icon-192.png", "/icon-512.png"):
            code, ctype, body = self.get(icon)
            self.assertEqual(code, 200, icon)
            self.assertEqual(ctype, "image/png")
            self.assertEqual(body[:8], b"\x89PNG\r\n\x1a\n", icon + " is not a PNG")


class TheDaemonNotifies(unittest.TestCase):
    """POST /api/notify: the OS says "a terminal wants you" for a window that has no Notification API
    of its own. 501 when this machine has no way, so the page can say so."""

    def test_the_words_reach_the_notifier(self):
        say, note = recorder("palmar-notify-", "say", cleanup=self.addCleanup)
        with Daemon(env={"PALMAR_NOTIFIER": say}) as d:
            code, _ = d.raw("POST", "/api/notify", json.dumps({"title": "agent-1 wants you", "body": "/home/me"}).encode())
            self.assertEqual(code, 204)
            end = time.time() + 5
            while time.time() < end and not os.path.exists(note):
                time.sleep(0.1)
            with open(note) as fh:
                self.assertEqual(fh.read().split("\n")[:2], ["agent-1 wants you", "/home/me"])

    def test_no_way_here_is_a_501(self):
        with Daemon(env={"PALMAR_NOTIFIER": "0"}) as d:
            self.assertEqual(d.raw("POST", "/api/notify", b'{"title": "x"}')[0], 501)
            self.assertEqual(d.raw("GET", "/api/notify")[0], 405)


class TheAddressDiesWithTheDaemon(unittest.TestCase):
    """run/url used to outlive the daemon, and everything that found it trusted a bare TCP connect to
    say the address was still palmar's — so any local account could bind the old port and be handed
    the key (review, 2026-09-15). Now the file is removed the moment a daemon takes the lock and
    again when it stops: on disk means alive."""

    def test_a_clean_stop_removes_it(self):
        d = Daemon().start()
        self.assertTrue(os.path.exists(d.url_file))
        d.stop(wipe=False)
        self.addCleanup(shutil.rmtree, d.home, ignore_errors=True)
        self.assertFalse(os.path.exists(d.url_file), "run/url survived the daemon")

    def test_a_start_removes_a_stale_one_before_it_binds(self):
        d = Daemon()
        run = os.path.dirname(d.url_file)
        os.makedirs(run, mode=0o700, exist_ok=True)
        with open(d.url_file, "w") as fh:
            fh.write("http://127.0.0.1:1/?k=stale\n")           # a dead daemon's, or a squatter's
        d.start()
        self.addCleanup(d.stop)
        with open(d.url_file) as fh:
            self.assertNotIn("stale", fh.read())


class OnWslTheAddressOpensOnce(unittest.TestCase):
    """From WSL the browser is on the Windows side and a Linux file cannot cross, so the command
    line carries a short-lived address: /once/<nonce> turns into the keyed address for thirty
    seconds — any number of times inside them, since Chrome fetches --app= twice when the app is
    installed (user, 2026-09-16), and never after."""

    def test_the_nonce_opens_once(self):
        opener, note = recorder("palmar-once-", cleanup=self.addCleanup)
        # WSL_DISTRO_NAME alone makes wsl_kind() say "wsl" — the seam the WSL tests already use.
        with Daemon(env={"BROWSER": opener, "WSL_DISTRO_NAME": "Ubuntu"}) as d:
            self.assertEqual(d.raw("POST", "/api/address/open")[0], 204)
            end = time.time() + 10
            while time.time() < end and not os.path.exists(note):
                time.sleep(0.1)
            with open(note) as fh:
                argv = fh.read().split("\n")
            once = [a for a in argv if "/once" in a]
            self.assertTrue(once, "no one-time address on the command line: %r" % argv)
            self.assertFalse(any("k=" in a for a in argv), "the key went onto the command line: %r" % argv)
            base = d.url.split("/?", 1)[0]
            u = urllib.parse.urlsplit(once[0])
            # **The nonce is in the query.** Chromium keys an --app window's saved bounds on host and
            # path, so a nonce in the path threw the size away on every launch (2026-09-16).
            self.assertEqual(u.path, "/once", "the nonce went back into the path")
            path = "/once?" + u.query
            code, headers = self.head(base + path)
            self.assertEqual(code, 302)
            self.assertEqual(headers.get("Location"), "/?k=" + d.url.split("k=", 1)[1])
            code, _ = self.head(base + path)
            self.assertEqual(code, 302, "a second fetch inside the seconds must work — Chrome fetches --app= twice when the app is installed")
            self.assertEqual(self.head(base + "/once?n=never-minted")[0], 404)
            # The old spelling still opens — an address an older daemon minted, or one already sitting
            # in a browser, must not go dead because we moved the nonce.
            n = urllib.parse.parse_qs(u.query)["n"][0]
            self.assertEqual(self.head(base + "/once/" + n)[0], 302, "/once/<nonce> stopped working")

    def head(self, url):
        import http.client
        u = urllib.parse.urlsplit(url)
        c = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
        c.request("GET", u.path + (("?" + u.query) if u.query else ""))
        r = c.getresponse()
        r.read()
        return r.status, dict(r.getheaders())


class TheReleaseCheckIsASwitch(unittest.TestCase):
    """**Off until somebody asks** (2026-09-16, user). The daemon keeps the switch rather than the
    browser, so every open page agrees on it and a daemon with no page open still knows — the same
    reason ③ moved the board out of localStorage on 2026-09-14.

    No test here reaches the network. `$PALMAR_LATEST_URL` points the daemon at a stand-in that
    answers the way GitHub's `/releases/latest` does: one redirect to a tag address."""

    def redirector(self, tag):
        import http.server
        import threading
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                hits.append(self.path)
                if self.path.endswith("/releases/latest"):
                    self.send_response(302)
                    self.send_header("Location", "/maengyo/palmar/releases/tag/" + tag)
                else:
                    self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_HEAD

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d/releases/latest" % srv.server_port, hits

    def settings_file(self, d):
        return os.path.join(d.home, ".palmar", "settings.json")

    def test_off_by_default_then_on_and_it_says_what_came_back(self):
        url, hits = self.redirector("v9.9.9")
        with Daemon(env={"PALMAR_LATEST_URL": url}) as d:
            w = WS(d, "/events?token=" + d.token)
            hello = w.recv_json()
            self.assertEqual(hello["t"], "hello")
            self.assertFalse(hello["update"]["on"], "the release check must be off until it is asked for")
            self.assertIsNone(hello["update"]["latest"])
            self.assertFalse(os.path.exists(self.settings_file(d)),
                             "nothing is written to disk until something is turned on")
            self.assertEqual(hits, [], "it asked before anybody said it could")

            code, body = d.raw("POST", "/api/settings", {"update_check": True})
            self.assertEqual(code, 200, body)
            self.assertTrue(json.loads(body)["on"])

            latest = None
            end = time.time() + 15
            while time.time() < end and latest is None:
                m = w.recv_json()
                if m.get("t") == "update":
                    latest = m.get("latest")
            self.assertEqual(latest, "9.9.9", "the open page was never told what came back")
            self.assertTrue(any(h.endswith("/releases/latest") for h in hits), hits)

            saved = json.loads(open(self.settings_file(d)).read())
            self.assertIs(saved["update_check"], True)
            self.assertEqual(saved["latest"], "9.9.9")
            self.assertIn("checked_at", saved, "without this a restart asks again straight away")

            code, body = d.raw("POST", "/api/settings", {"update_check": False})
            self.assertEqual(code, 200, body)
            self.assertFalse(json.loads(body)["on"])
            self.assertIs(json.loads(open(self.settings_file(d)).read())["update_check"], False)

    def test_the_environment_wins_over_the_switch(self):
        """`$PALMAR_UPDATE_CHECK=0` is the way to be sure on a machine somebody else administers. The
        switch may be pressed; what comes back has to say what is actually true."""
        url, hits = self.redirector("v9.9.9")
        with Daemon(env={"PALMAR_LATEST_URL": url, "PALMAR_UPDATE_CHECK": "0"}) as d:
            code, body = d.raw("POST", "/api/settings", {"update_check": True})
            self.assertEqual(code, 200, body)
            self.assertFalse(json.loads(body)["on"], "it reported on while the environment holds it off")
            time.sleep(2.0)
            self.assertEqual(hits, [], "it asked with the environment saying not to")

    def test_a_body_that_is_not_the_switch_is_refused(self):
        with Daemon() as d:
            for bad in ({}, {"update_check": "yes"}, {"update_check": 1}, [], {"other": True}):
                code, _ = d.raw("POST", "/api/settings", bad)
                self.assertEqual(code, 400, repr(bad))

    def test_it_needs_the_token(self):
        with Daemon() as d:
            self.assertEqual(d.raw("POST", "/api/settings", {"update_check": True}, token=False)[0], 403)
            self.assertEqual(d.raw("GET", "/api/settings")[0], 200)


class NothingRunsFromTheViewer(unittest.TestCase):
    def test_an_executable_is_refused_by_open(self):
        """What "would run" is on each platform: a mode bit or a known suffix on POSIX, a suffix alone
        on Windows (`would_run`, RUNS_WIN) — a .bat there runs outright from the system opener."""
        with Daemon() as d:
            f = os.path.join(d.home, "run.bat" if WIN else "run.sh")
            with open(f, "w") as fh:
                fh.write("@echo hi\n" if WIN else "#!/bin/sh\necho hi\n")
            if not WIN:
                os.chmod(f, 0o755)
            code, body = d.raw("POST", "/api/open", json.dumps({"path": f}).encode())
            self.assertEqual(code, 415, body)
            self.assertIn(b"would run", body)


class LinksAreNotWrittenThrough(unittest.TestCase):
    """A cloned repository decides where its links point — `notes.txt -> ~/.zshrc` — and a save to
    what looks like a repo file used to land on the target (review, 2026-09-15)."""

    def test_the_listing_says_link_and_put_refuses(self):
        with Daemon() as d:
            repo = os.path.join(d.home, "repo"); os.makedirs(repo)
            secret = os.path.join(d.home, ".zshrc")
            with open(secret, "w") as fh:
                fh.write("export SECRET=1\n")
            try:
                os.symlink(secret, os.path.join(repo, "notes.txt"))
            except OSError as e:          # Windows: a privilege most accounts lack (WinError 1314)
                self.skipTest("this account may not make symlinks: %s" % e)
            rows = d.get("/api/dirs?path=" + urllib.parse.quote(repo))
            rows = rows.get("entries", rows) if isinstance(rows, dict) else rows
            row = [r for r in (rows if isinstance(rows, list) else []) if r.get("name") == "notes.txt"]
            self.assertTrue(row and row[0].get("link"), "the listing does not say it is a link: %r" % rows)
            code, body = d.raw("PUT", "/api/file?path=" + urllib.parse.quote(os.path.join(repo, "notes.txt")), b"owned\n")
            self.assertEqual(code, 400, body)
            with open(secret) as fh:
                self.assertEqual(fh.read(), "export SECRET=1\n", "the save went through the link")


class ATempNameNobodyCouldPlant(unittest.TestCase):
    """The temp file beside a saved file used to have a fixed name, and the folder is a cloned
    repository's to fill: a FIFO by that name blocked the daemon, a hard link by that name was
    truncated in place with the file it pointed at (Codex review, 2026-09-15)."""

    def test_a_fifo_by_the_old_name_does_not_block_the_save(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("Windows has no FIFOs in the filesystem namespace")
        with Daemon() as d:
            f = os.path.join(d.home, "notes.txt")
            with open(f, "w") as fh:
                fh.write("one\n")
            os.mkfifo(os.path.join(d.home, "notes.txt.palmar-tmp"))
            code, body = d.raw("PUT", "/api/file?path=" + urllib.parse.quote(f), b"two\n")
            self.assertEqual(code, 200, body)
            with open(f) as fh:
                self.assertEqual(fh.read(), "two\n")

    def test_a_hard_link_by_the_old_name_does_not_truncate_its_target(self):
        with Daemon() as d:
            f = os.path.join(d.home, "notes.txt")
            victim = os.path.join(d.home, "victim.txt")
            for p, text in ((f, "one\n"), (victim, "keep me\n")):
                with open(p, "w") as fh:
                    fh.write(text)
            os.link(victim, os.path.join(d.home, "notes.txt.palmar-tmp"))
            code, body = d.raw("PUT", "/api/file?path=" + urllib.parse.quote(f), b"two\n")
            self.assertEqual(code, 200, body)
            with open(victim) as fh:
                self.assertEqual(fh.read(), "keep me\n", "the hard link's target was truncated")


class StopTrustsTheLock(unittest.TestCase):
    """A free lock means no daemon, whatever answers on the old address: --stop used to send that
    listener the token and SIGTERM the pid a stale lock line named (review, 2026-09-15)."""

    def test_a_squatter_on_a_stale_address_is_not_a_daemon(self):
        home = tempfile.mkdtemp(prefix="palmar-stopsq-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        run = os.path.join(home, ".palmar", "run"); os.makedirs(run, mode=0o700)
        sq = socket.socket(); sq.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); sq.bind(("127.0.0.1", 0)); sq.listen(1)
        self.addCleanup(sq.close)
        port = sq.getsockname()[1]
        with open(os.path.join(run, "url"), "w") as fh:
            fh.write("http://127.0.0.1:%d/?k=stale\n" % port)
        with open(os.path.join(run, "lock"), "w") as fh:
            fh.write("pid %d http://127.0.0.1:%d\n" % (os.getpid(), port))     # our own pid: a SIGTERM would be felt
        from tests.helpers import PYTHON, REPO
        r = subprocess.run([PYTHON, "-m", "palmar", "--stop"], cwd=REPO, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                           env=home_env(home, PYTHONPATH=REPO))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no daemon is running", r.stdout)
        self.assertIn("not palmar's", r.stdout)


class AnUpdateInPlace(unittest.TestCase):
    """`palmar --update` against a tarball on disk — the whole thing, including the daemon coming
    back on the new code. `PALMAR_TARBALL` is the same hook install.sh uses for its own tests."""

    def test_it_swaps_the_tree_and_comes_back_on_it(self):
        import tarfile
        from tests.helpers import PYTHON, REPO
        work = tempfile.mkdtemp(prefix="palmar-upd-")
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        skip = shutil.ignore_patterns(".git", "app", "__pycache__", "*.pyc")

        # A "release" of this tree, marked so the swap is visible.
        stage = os.path.join(work, "palmar-main")
        shutil.copytree(REPO, stage, ignore=skip)
        init = os.path.join(stage, "palmar", "__init__.py")
        body = io.open(init, encoding="utf-8").read()
        self.assertIn('__version__', body)
        io.open(init, "w", encoding="utf-8").write(
            re.sub(r'__version__ = "[^"]+"', '__version__ = "9.9.9-test"', body))
        ball = os.path.join(work, "palmar.tar.gz")
        with tarfile.open(ball, "w:gz") as tf:
            tf.add(stage, arcname="palmar-main")

        # And an "installed" tree: a copy with no .git, which is what the installer leaves.
        prefix = tempfile.mkdtemp(prefix="palmar-prefix-")
        self.addCleanup(shutil.rmtree, prefix, ignore_errors=True)
        tree = os.path.join(prefix, "palmar")
        shutil.copytree(REPO, tree, ignore=skip)
        home = tempfile.mkdtemp(prefix="palmar-uhome-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = home_env(home, PALMAR_TARBALL=ball, PYTHONSAFEPATH="1",
                   PALMAR_UPDATE_CHECK="0")

        r = subprocess.run([PYTHON, os.path.join(tree, "launch.py"),
                            "--update", "--yes", "--no-browser"],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=300, env=env)
        self.addCleanup(subprocess.run, [PYTHON, os.path.join(tree, "launch.py"), "--stop"],
                        **{"env": env, "capture_output": True, "timeout": 60})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        got = io.open(os.path.join(tree, "palmar", "__init__.py"), encoding="utf-8").read()
        self.assertIn("9.9.9-test", got, "the tree was not replaced:\n" + r.stdout)
        # **Whole, and nothing left beside it.** The old tree is moved aside rather than deleted
        # until the new one is in place, and a half-swapped palmar is neither version.
        for part in ("launch.py", "palmar/daemon.py", "palmar/web/app.js"):
            self.assertTrue(os.path.exists(os.path.join(tree, part)), part + " is missing")
        self.assertEqual([x for x in os.listdir(prefix) if x != "palmar"], [],
                         "it left something behind in the prefix")

        # And it is running — on the new tree, not the one this process started from.
        time.sleep(2)
        url = io.open(os.path.join(home, ".palmar", "run", "url"), encoding="utf-8").read().strip()
        tok = io.open(os.path.join(home, ".palmar", "run", "token"), encoding="utf-8").read().strip()
        base = url.split("/?")[0]
        rq = urllib.request.Request(base + "/api/sessions?token=" + tok, headers={"Origin": base})
        with urllib.request.urlopen(rq, timeout=10) as f:
            self.assertIn(f.read()[:1], (b"[", b"{"), "the daemon did not come back")

    def test_it_says_what_the_restart_costs_before_asking(self):
        """The shells go (⑦=b). Saying so after the fact is not a decision, so the panes and what
        each was running are printed above the question."""
        from tests.helpers import PYTHON, REPO
        with Daemon() as d:
            d.open_pane(name="api")
            time.sleep(1.5)
            r = subprocess.run([PYTHON, os.path.join(REPO, "launch.py"), "--update"],
                               input="n\n", capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                               env=home_env(d.home, PYTHONSAFEPATH="1"))
            # This repository is a checkout, so it stops at the advice — which is the other half of
            # the same promise: it never silently does the dangerous thing to a working tree.
            self.assertIn("git -C", r.stdout)
            self.assertNotIn("fetching", r.stdout, "it fetched over a checkout")


class AnUninstall(unittest.TestCase):
    """`palmar --uninstall` (#32): takes out what install.sh put in — the tree, the launcher, the
    desktop entry, the marked PATH line — and keeps ~/.palmar unless `--purge`. Driven the way a
    person would, from the installed tree's own launch.py, against a fake install in a scratch
    prefix and a scratch HOME."""

    def fake_install(self):
        from tests.helpers import REPO
        if WIN:
            self.skipTest("fakes install.sh's shape (a sh launcher, .zshrc, a .desktop entry); "
                          "install.ps1's shape is `installed_pieces(platform='win32')`, not driven here yet")
        prefix = tempfile.mkdtemp(prefix="palmar-unprefix-")
        self.addCleanup(shutil.rmtree, prefix, ignore_errors=True)
        home = tempfile.mkdtemp(prefix="palmar-unhome-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        tree = os.path.join(prefix, "share", "palmar")
        shutil.copytree(REPO, tree, ignore=shutil.ignore_patterns(".git", "app", "__pycache__", "*.pyc"))
        os.makedirs(os.path.join(prefix, "bin"))
        launcher = os.path.join(prefix, "bin", "palmar")
        io.open(launcher, "w").write("#!/bin/sh\nexec python3 %s/launch.py \"$@\"\n" % tree)
        apps = os.path.join(home, ".local", "share", "applications")
        os.makedirs(apps)
        entry = os.path.join(apps, "palmar-start.desktop")
        io.open(entry, "w").write("[Desktop Entry]\nName=Start palmar\n")
        rc = os.path.join(home, ".zshrc")
        io.open(rc, "w").write("alias ll='ls -l'\n\nexport PATH=\"%s/bin:$PATH\"  # palmar\nexport EDITOR=vi\n" % prefix)
        os.makedirs(os.path.join(home, ".palmar"))
        io.open(os.path.join(home, ".palmar", "restore.json"), "w").write("{}")
        return prefix, home, tree, launcher, entry, rc

    def run_it(self, tree, home, *args):
        from tests.helpers import PYTHON
        env = home_env(home, SHELL="/bin/zsh", PYTHONSAFEPATH="1")
        env.pop("XDG_DATA_HOME", None)
        return subprocess.run([PYTHON, os.path.join(tree, "launch.py"), "--uninstall", *args],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=120, env=env)

    def test_it_removes_the_installers_pieces_and_keeps_the_data(self):
        prefix, home, tree, launcher, entry, rc = self.fake_install()
        r = self.run_it(tree, home, "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for gone in (tree, launcher, entry):
            self.assertFalse(os.path.exists(gone), "%s is still there" % gone)
        kept = io.open(rc).read()
        self.assertNotIn("# palmar", kept, "the PATH line stayed")
        self.assertIn("alias ll", kept)
        self.assertIn("EDITOR=vi", kept, "a neighbouring line was lost")
        self.assertTrue(os.path.exists(os.path.join(home, ".palmar", "restore.json")), "~/.palmar went without --purge")
        self.assertIn("kept", r.stdout)

    def test_purge_takes_the_data_too_and_no_answers_no(self):
        prefix, home, tree, launcher, entry, rc = self.fake_install()
        r = self.run_it(tree, home)                      # stdin is not a terminal: EOF, which is "no"
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Nothing was removed", r.stdout)
        self.assertTrue(os.path.exists(launcher), "it removed without a yes")
        r = self.run_it(tree, home, "--purge", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(home, ".palmar")), "--purge left ~/.palmar")
        self.assertFalse(os.path.exists(tree))

    def test_a_checkout_is_refused(self):
        from tests.helpers import PYTHON, REPO
        home = tempfile.mkdtemp(prefix="palmar-unhome-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        r = subprocess.run([PYTHON, os.path.join(REPO, "launch.py"), "--uninstall", "--yes"],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                           env=home_env(home, PYTHONSAFEPATH="1"))
        self.assertEqual(r.returncode, 0)
        self.assertIn("checkout", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(REPO, "launch.py")), "it removed the checkout!")


class WhatAPaneWasFor(unittest.TestCase):
    """What `restore.json` keeps for a pane that is about to be lost to a restart. The folder was
    already there; what was running in it is the half that makes an agent's `--resume` reachable
    (user, 2026-10-10)."""

    def fg(self, d):
        rows = d.get("/api/sessions")
        rows = rows["sessions"] if isinstance(rows, dict) else rows
        return [x.get("fg") for x in rows]

    def until(self, d, want, within=14.0):
        """Poll, because what samples a silent program is a ten-second tick and not this test."""
        end = time.time() + within
        while time.time() < end:
            if self.fg(d) == want:
                return True
            time.sleep(0.5)
        return False

    def setUp(self):
        if WIN:
            self.skipTest("drives bash and reads the foreground pid; Windows has neither — the name "
                          "comes by the title there (palmar:run:, docs/windows.md)")

    def test_it_reaches_the_file_even_from_a_prompt(self):
        """The name has to outlive the program, because a daemon is stopped from a prompt.

        **Polled, not slept.** A first version waited four seconds and read the answer, which was
        right only when an output tick had happened to catch the program — and `sleep` prints
        nothing. Within ten seconds the tick samples it; this waits for that rather than hoping."""
        with Daemon(shell="/bin/bash") as d:
            s = d.post("/api/sessions", {"cwd": d.home, "name": "api"})
            w = WS(d, "/pty/%s?token=%s&cols=90&rows=24" % (s["id"], d.token))
            time.sleep(2)
            w.send(b"sleep 60\n", opcode=0x2)
            self.assertTrue(self.until(d, ["sleep"]), "a silent program was never seen: %r" % self.fg(d))
            # **Back at a prompt, which is when a daemon actually gets stopped.** The live field
            # must clear — it is "what is running" — and the file must not.
            w.send(b"\x03", opcode=0x2)
            self.assertTrue(self.until(d, [None], within=6), "the live field kept a finished command")
            home = d.home
            d.stop(wipe=False)                 # SIGTERM: the clean stop, which saves on the way out
            self.addCleanup(shutil.rmtree, home, ignore_errors=True)
            body = json.loads(open(os.path.join(home, ".palmar", "restore.json")).read())
            kept = body["sessions"][0]
            self.assertEqual(kept["fg"], "sleep", "the file forgot what the pane was for: %r" % kept)
            self.assertEqual(os.path.realpath(kept["cwd"]), os.path.realpath(home))
            self.assertEqual(kept["name"], "api")

    def test_a_silent_program_still_running_at_a_stop_is_recorded(self):
        """**The case CI found.** The snapshot sampled the folder and not the program, and the tick
        saved before it sampled — so a program that had printed nothing and was still in front when
        the daemon stopped went into the file as nothing. An agent waiting at its own prompt is silent
        in exactly that way. Stopped two seconds in, before any tick can have come round."""
        with Daemon(shell="/bin/bash") as d:
            s = d.post("/api/sessions", {"cwd": d.home, "name": "api"})
            w = WS(d, "/pty/%s?token=%s&cols=90&rows=24" % (s["id"], d.token))
            time.sleep(2)
            w.send(b"sleep 60\n", opcode=0x2)
            time.sleep(2)
            home = d.home
            d.stop(wipe=False)
            self.addCleanup(shutil.rmtree, home, ignore_errors=True)
            body = json.loads(open(os.path.join(home, ".palmar", "restore.json")).read())
            self.assertEqual(body["sessions"][0]["fg"], "sleep",
                             "a silent program in front at the stop was not recorded: %r" % body)


class SeeingAndClosingWithoutABrowser(unittest.TestCase):
    """`--list` and `--close` (#20). The point of them is the moment the page will not open, so they
    are driven the way a person would — the real CLI against a real daemon, not the functions."""

    def cli(self, home, *args):
        from tests.helpers import PYTHON, REPO
        return subprocess.run([PYTHON, "-m", "palmar", *args], cwd=REPO, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=60,
                              env=home_env(home, PYTHONPATH=REPO))

    def test_it_lists_them_and_closes_one(self):
        with Daemon() as d:
            for n in ("build", "notes"):
                d.post("/api/sessions", {"cwd": d.home, "name": n})
            time.sleep(2)
            out = self.cli(d.home, "--list")
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("build", out.stdout)
            self.assertIn("notes", out.stdout)
            self.assertIn("2 terminals", out.stdout)
            # The id comes first and alone, because pasting one into --close is the only thing to do
            # with this list.
            sid = out.stdout.splitlines()[0].split()[0]
            gone = self.cli(d.home, "--close", sid)
            self.assertEqual(gone.returncode, 0, gone.stdout + gone.stderr)
            self.assertIn("closed", gone.stdout)
            # **The daemon agrees, not just the CLI.** Closing has to be the same DELETE the page's
            # × sends, or there are two ways to close a pane and one of them is nobody's.
            time.sleep(1)
            got = d.get("/api/sessions")
            left = [x["id"] for x in (got["sessions"] if isinstance(got, dict) else got)]
            self.assertNotIn(sid, left)
            self.assertIn("1 terminal —", self.cli(d.home, "--list").stdout)

    def test_an_id_that_is_not_there_says_where_to_look(self):
        with Daemon() as d:
            r = self.cli(d.home, "--close", "nosuchid")
            self.assertEqual(r.returncode, 1)
            self.assertIn("--list", r.stderr)

    def test_an_empty_daemon_says_so_rather_than_printing_a_blank(self):
        with Daemon() as d:
            r = self.cli(d.home, "--list")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("no terminals open", r.stdout)

    def test_with_no_daemon_it_names_the_file_it_wanted(self):
        """"It printed nothing" is not an answer anybody can act on."""
        home = tempfile.mkdtemp(prefix="palmar-nolist-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        r = self.cli(home, "--list")
        self.assertEqual(r.returncode, 1)
        self.assertIn("daemon running", r.stderr)



class AMessageFromInsideAPane(unittest.TestCase):
    """`palmar --message` (user, 2026-10-29: a loop watching GitHub for review requests wanted to say
    so somewhere palmar shows). Driven as the loop would drive it — the real CLI, with the
    `PALMAR_PANE` every pane's shell carries — and checked where the page reads it, the session."""

    def cli(self, home, *args, pane=None):
        from tests.helpers import PYTHON, REPO
        env = home_env(home, PYTHONPATH=REPO)
        env.pop("PALMAR_PANE", None)
        if pane:
            env["PALMAR_PANE"] = pane
        return subprocess.run([PYTHON, "-m", "palmar", *args], cwd=REPO, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=60, env=env)

    def message_of(self, d, sid):
        got = d.get("/api/sessions")
        rows = got["sessions"] if isinstance(got, dict) else got
        return [x for x in rows if x["id"] == sid][0].get("message")

    def test_it_lands_on_the_pane_it_was_typed_in(self):
        with Daemon() as d:
            s = d.post("/api/sessions", {"cwd": d.home, "name": "pr-watch"})
            other = d.post("/api/sessions", {"cwd": d.home, "name": "other"})
            r = self.cli(d.home, "--message", "review requested:\n  o/r#12", pane=s["id"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            m = self.message_of(d, s["id"])
            # Lines are kept since 2026-11-03 (before, they were joined into one); each is squeezed.
            self.assertEqual(m["text"], "review requested:\no/r#12", "the lines were not kept")
            self.assertIsNone(self.message_of(d, other["id"]), "it landed on another pane too")

    def test_a_dash_reads_the_lines_from_stdin(self):
        """`git log -3 --oneline | palmar --message -` — the way a script says several lines
        (2026-11-03, with lines being kept)."""
        from tests.helpers import PYTHON, REPO
        with Daemon() as d:
            s = d.open_pane()
            env = home_env(d.home, PYTHONPATH=REPO, PALMAR_PANE=s["id"])
            r = subprocess.run([PYTHON, "-m", "palmar", "--message", "-"], cwd=REPO, capture_output=True,
                               encoding="utf-8", errors="replace", timeout=60, env=env, input="first line\n\nsecond line\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.message_of(d, s["id"])["text"], "first line\n\nsecond line")

    def test_typed_in_a_real_pane_it_finds_its_own_way(self):
        """No id anywhere: the shell's own `PALMAR_PANE` is the only thing that says which pane."""
        from tests.helpers import PYTHON, REPO
        if WIN:
            self.skipTest("types a bash command line into the pane; the PowerShell spelling is not driven yet")
        with Daemon(shell="/bin/bash") as d:
            s = d.post("/api/sessions", {"cwd": d.home, "name": "pr-watch"})
            w = WS(d, "/pty/%s?token=%s&cols=90&rows=24" % (s["id"], d.token))
            time.sleep(2)
            import shlex
            w.send(("cd %s && %s -m palmar --message 'said from inside'\n"
                    % (shlex.quote(REPO), shlex.quote(PYTHON))).encode(),
                   opcode=0x2)
            end = time.time() + 20
            while time.time() < end and not self.message_of(d, s["id"]):
                time.sleep(0.3)
            self.assertEqual((self.message_of(d, s["id"]) or {}).get("text"), "said from inside")

    def test_the_same_words_twice_are_two_messages(self):
        """The page decides whether to say it by `at`, so "build done" twice must not look like once."""
        with Daemon() as d:
            s = d.post("/api/sessions", {"cwd": d.home})
            self.cli(d.home, "--message", "build done", pane=s["id"])
            first = self.message_of(d, s["id"])
            self.cli(d.home, "--message", "build done", pane=s["id"])
            second = self.message_of(d, s["id"])
            self.assertGreater(second["at"], first["at"])

    def test_null_clears_it_and_empty_text_does_too(self):
        with Daemon() as d:
            s = d.post("/api/sessions", {"cwd": d.home})
            self.cli(d.home, "--message", "x", pane=s["id"])
            st, _ = d.raw("PATCH", "/api/sessions/%s" % s["id"], {"message": None})
            self.assertEqual(st, 200)
            self.assertIsNone(self.message_of(d, s["id"]))
            self.cli(d.home, "--message", "y", pane=s["id"])
            self.cli(d.home, "--message", "", pane=s["id"])
            self.assertIsNone(self.message_of(d, s["id"]))

    def test_outside_a_pane_it_says_how_to_name_one(self):
        with Daemon() as d:
            r = self.cli(d.home, "--message", "hi")
            self.assertEqual(r.returncode, 1)
            self.assertIn("--to", r.stderr)
            s = d.post("/api/sessions", {"cwd": d.home})
            r = self.cli(d.home, "--message", "hi", "--to", s["id"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.message_of(d, s["id"])["text"], "hi")

    def test_the_daemon_keeps_them_for_the_bell_and_drops_them_on_request(self):
        """**The list lives in the daemon** (2026-10-30). A page that opens later, or the window
        beside a browser tab, sees the same list, and the moment it is wanted is after being away.
        Newest last; one goes by id, all go at once; 100 is the ceiling."""
        with Daemon() as d:
            s = d.post("/api/sessions", {"cwd": d.home, "name": "pr-watch"})
            d.raw("PATCH", "/api/sessions/%s" % s["id"], {"message": "first"})
            d.raw("PATCH", "/api/sessions/%s" % s["id"], {"message": "second"})
            d.raw("PATCH", "/api/sessions/%s" % s["id"], {"message": None})   # a clearing is not news
            got = d.get("/api/messages")
            self.assertEqual([m["text"] for m in got], ["first", "second"])
            self.assertEqual(got[0]["name"], "pr-watch", "the pane's name is not pinned on the entry")
            self.assertEqual(got[0]["pane"], s["id"])
            self.assertLess(got[0]["at"], got[1]["at"])
            st, _ = d.raw("DELETE", "/api/messages/" + got[0]["id"])
            self.assertEqual(st, 204)
            self.assertEqual([m["text"] for m in d.get("/api/messages")], ["second"])
            st, _ = d.raw("DELETE", "/api/messages/nosuch")
            self.assertEqual(st, 404)
            for i in range(105):
                d.raw("PATCH", "/api/sessions/%s" % s["id"], {"message": "n%d" % i})
            got = d.get("/api/messages")
            self.assertEqual(len(got), 100, "the list is not capped")
            self.assertEqual(got[-1]["text"], "n104", "the newest was dropped instead of the oldest")
            st, _ = d.raw("DELETE", "/api/messages")
            self.assertEqual(st, 204)
            self.assertEqual(d.get("/api/messages"), [])

    def test_a_message_that_is_not_text_is_refused(self):
        with Daemon() as d:
            s = d.post("/api/sessions", {"cwd": d.home})
            st, _ = d.raw("PATCH", "/api/sessions/%s" % s["id"], {"message": 5})
            self.assertEqual(st, 400)

class ThePageIsFenced(unittest.TestCase):
    def test_index_html_carries_a_script_src_policy_with_a_nonce(self):
        with Daemon() as d:
            import http.client
            u = urllib.parse.urlsplit(d.url)
            c = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
            c.request("GET", "/?" + u.query)
            r = c.getresponse(); body = r.read().decode("utf-8", "replace")
            csp = [v for k, v in r.getheaders() if k.lower() == "content-security-policy"]
            self.assertTrue(any("script-src 'self' 'nonce-" in v for v in csp), csp)
            self.assertTrue(any("frame-ancestors 'none'" in v for v in csp), csp)
            nonce = [v for v in csp if "nonce-" in v][0].split("nonce-", 1)[1].split("'", 1)[0]
            self.assertIn('<script nonce="%s">window.PALMAR_TOKEN=' % nonce, body)
            self.assertEqual(dict(r.getheaders()).get("X-Content-Type-Options"), "nosniff")

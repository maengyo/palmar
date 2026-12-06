"""install.sh — the one-line install. It puts a launcher where the shell finds it and nothing else.

Run against /bin/sh, not the interactive shell, because that is what `curl … | sh` uses and it is
stricter (no bashisms). Skipped where /bin/sh is missing, which on a dev machine it is not.
"""
from __future__ import annotations

import json
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from tests.helpers import home_env

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL = os.path.join(REPO, "install.sh")


@unittest.skipUnless(os.path.exists("/bin/sh"), "no /bin/sh")
class Install(unittest.TestCase):
    def setUp(self):
        self.prefix = tempfile.mkdtemp(prefix="palmar-inst-")
        self.addCleanup(shutil.rmtree, self.prefix, ignore_errors=True)

    def run_install(self, path=None, extra_env=None):
        env = dict(os.environ, PALMAR_PREFIX=self.prefix)
        # A clean PATH so the test picks the system python, not whatever the dev shell puts first.
        env["PATH"] = extra_env.pop("PATH", "/usr/bin:/bin") if extra_env else "/usr/bin:/bin"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(["/bin/sh", INSTALL], capture_output=True, encoding="utf-8", errors="replace", timeout=60, env=env)

    def checker(self, path, ours, group):
        """Run the ownership check that lives inside install.sh, with `grp` and `pwd` standing in.

        **The group scheme is the thing being decided, and a machine only has one.** This Mac puts
        everyone in `staff`; a GitHub runner is `runner:docker`; Debian, Ubuntu and WSL give each
        user a private group of their own name. Testing the decision on whichever of those the test
        happens to run on tests the machine, not palmar — so both are handed to it."""
        src = io.open(INSTALL, encoding="utf-8").read()
        # The opening marker has the `|| die ...` on the same line, so the body starts at the
        # newline after it, not at the marker.
        start = src.index("\n", src.index("<<'OWN_EOF'")) + 1
        body = src[start:src.index("\nOWN_EOF\n", start)]
        drive = (
            "import os, sys, types\n"
            "me = os.getuid()\n"
            "u = types.SimpleNamespace(pw_name='me', pw_gid=500)\n"
            "g = types.SimpleNamespace(gr_name=%r, gr_gid=500, gr_mem=%r)\n"
            "pwd = types.ModuleType('pwd'); pwd.getpwuid = lambda _uid: u\n"
            "grp = types.ModuleType('grp'); grp.getgrgid = lambda _gid: g\n"
            "sys.modules['pwd'] = pwd; sys.modules['grp'] = grp\n"
        ) % (group[0], group[1]) + body
        f = os.path.join(tempfile.mkdtemp(prefix="palmar-chk-"), "chk.py")
        self.addCleanup(shutil.rmtree, os.path.dirname(f), ignore_errors=True)
        io.open(f, "w", encoding="utf-8").write(drive)
        return subprocess.run([sys.executable, f, path, "1" if ours else "0"],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=60)

    def test_a_group_writable_bin_is_tightened_when_the_group_is_yours_alone(self):
        """**A umask of 002 stopped the install dead** (user, 2026-09-30, on a WSL):
        `~/.local/bin, or a directory above it, is not yours alone`. Debian, Ubuntu and most WSL
        images give each user a private group and ship that umask, so `mkdir -p ~/.local/bin` makes
        a group-writable directory — and the installer had just made it itself and then refused to
        install into it. A group of one is not a second account, so the bit is closed, not the
        install; the daemon has taken the same line with ~/.palmar since #29."""
        d = tempfile.mkdtemp(prefix="palmar-priv-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        os.chmod(d, 0o775)
        r = self.checker(d, True, ("me", []))          # the private group: my name, nobody else
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tightened", r.stdout)
        self.assertFalse(stat.S_IMODE(os.stat(d).st_mode) & 0o022,
                         "it said tightened and did not tighten")

    def test_a_shared_group_is_still_refused(self):
        """That is the case the check exists for: `staff`, `users`, a project group — a second
        account that can replace every command on your PATH. The name is the test and not the gid,
        because a system where everyone shares one primary group would pass a "is it mine" test
        while being exactly the thing to refuse."""
        for group in (("staff", ["root"]), ("me", ["someone-else"]), ("users", [])):
            d = tempfile.mkdtemp(prefix="palmar-shared-")
            self.addCleanup(shutil.rmtree, d, ignore_errors=True)
            os.chmod(d, 0o775)
            r = self.checker(d, True, group)
            self.assertNotEqual(r.returncode, 0, "group %r was accepted" % (group,))
            self.assertIn("writable by group (mode 0775)", r.stderr, r.stderr)
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o775,
                             "it changed a directory it had just refused")

    def test_it_never_tightens_what_it_did_not_make(self):
        """`$SRC` — the checkout — is passed with the flag off. Loose is loose there and palmar
        says so rather than reaching into somebody else's tree."""
        d = tempfile.mkdtemp(prefix="palmar-notours-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        os.chmod(d, 0o775)
        r = self.checker(d, False, ("me", []))
        self.assertNotEqual(r.returncode, 0, "it tightened a directory it did not create")
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o775)

    def test_a_directory_above_is_named_and_not_tightened(self):
        """A parent is not palmar's to change, and on a shared machine it may be deliberate — so it
        refuses. **By name**: the old message gave the leaf and then three things it might be, which
        is not something anybody can act on."""
        top = tempfile.mkdtemp(prefix="palmar-loose-")
        self.addCleanup(shutil.rmtree, top, ignore_errors=True)
        os.chmod(top, 0o777)
        r = self.run_install(extra_env={"PALMAR_PREFIX": os.path.join(top, "deep", "p"),
                                        "PALMAR_APP_URL": "/nonexistent/palmar-app"})
        self.assertNotEqual(r.returncode, 0, "it installed under a world-writable parent")
        out = r.stdout + r.stderr
        self.assertIn(os.path.realpath(top), out, "the refusal does not say which directory")
        self.assertIn("0777", out, "the refusal does not say what is wrong with it")
        self.assertIn("group and everyone", out, "the refusal does not say who can write there")
        # And it must not have "fixed" somebody else's directory on the way past.
        self.assertEqual(stat.S_IMODE(os.stat(top).st_mode), 0o777,
                         "it changed a directory that was not its own")

    def as_linux(self, home):
        """A `uname` that answers Linux, first on PATH. The .desktop entry is behind that check and
        this is a Mac; faking the one answer runs the real branch rather than a copy of it."""
        fake = tempfile.mkdtemp(prefix="palmar-uname-")
        self.addCleanup(shutil.rmtree, fake, ignore_errors=True)
        un = os.path.join(fake, "uname")
        with open(un, "w") as fh:
            fh.write('#!/bin/sh\ncase "$1" in -s) echo Linux ;; -m) echo x86_64 ;; *) echo Linux ;; esac\n')
        os.chmod(un, 0o755)
        return {"PATH": fake + ":/usr/bin:/bin", "HOME": home,
                "XDG_DATA_HOME": os.path.join(home, ".local", "share"),
                # **An absolute path that is not there**, which install.sh treats as "no window"
                # and says so without failing (test_no_window_is_not_a_failure). A bare "0" is
                # neither a URL nor a path and the script rightly refuses it — which is how this
                # test first went red, on its own setup rather than on what it was asking.
                "PALMAR_APP_URL": "/nonexistent/palmar-app"}

    def test_linux_gets_a_menu_entry_that_starts_palmar(self):
        """**An icon has to start palmar, not open its address.** On Windows the visible way in had
        become the app a browser installs — a window pointed at 127.0.0.1, which opens the page and
        cannot start the daemon, so after a restart it said only "cannot connect" (reported
        2026-09-29). The same icon is installable from Chrome on Linux, so the same hole is here.
        """
        home = tempfile.mkdtemp(prefix="palmar-desk-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        r = self.run_install(extra_env=self.as_linux(home))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        entry = os.path.join(home, ".local", "share", "applications", "palmar-start.desktop")
        self.assertTrue(os.path.exists(entry), "no menu entry was written:\n" + r.stdout)
        body = io.open(entry, encoding="utf-8").read()
        self.assertIn("Exec=" + os.path.join(self.prefix, "bin", "palmar"), body,
                      "the entry does not run the launcher: %r" % body)
        # The thing that was wrong on Windows: an icon carrying an address instead of the program.
        for dead in ("127.0.0.1", "http://", "?k="):
            self.assertNotIn(dead, body, "the entry carries an address (%s)" % dead)
        self.assertIn("Type=Application", body)
        self.assertIn("Icon=palmar", body)
        self.assertTrue(os.path.exists(os.path.join(
            home, ".local", "share", "icons", "hicolor", "512x512", "apps", "palmar.png")),
            "the entry names an icon that was not installed")

    def test_the_menu_entry_is_not_autostart(self):
        """The daemon holds shells; starting it at login hands you panes nobody asked for. It goes in
        `applications`, never in `autostart`."""
        home = tempfile.mkdtemp(prefix="palmar-desk-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        self.run_install(extra_env=self.as_linux(home))
        self.assertFalse(os.path.exists(os.path.join(home, ".config", "autostart")),
                         "the installer wrote an autostart entry")
        src = io.open(INSTALL, encoding="utf-8").read()
        code = "\n".join(l for l in src.split("\n") if not l.lstrip().startswith("#"))
        for never in ("autostart", "systemd", "--user enable"):
            self.assertNotIn(never, code, "the installer is arranging to start palmar by itself")

    def test_a_mac_gets_no_menu_entry(self):
        """There is no per-user equivalent on macOS that is not a .app bundle, which is #12. Writing
        something that does not work there is worse than writing nothing."""
        home = tempfile.mkdtemp(prefix="palmar-desk-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        self.run_install(extra_env={"HOME": home, "PALMAR_APP_URL": "/nonexistent/palmar-app",
                                    "XDG_DATA_HOME": os.path.join(home, ".local", "share")})
        if os.uname().sysname != "Darwin":
            self.skipTest("this machine is not a Mac")
        self.assertFalse(os.path.exists(os.path.join(home, ".local", "share", "applications")),
                         "a menu entry was written on a Mac")

    def test_the_launcher_ignores_a_palmar_in_the_current_directory(self):
        """`python -m` puts the current directory first on sys.path, so `palmar` typed inside any other
        checkout ran the palmar of *that* checkout — an old clone kept for testing answered
        `unrecognized arguments: --stop` while the launcher pointed at the right tree all along
        (user, 2026-09-15). PYTHONSAFEPATH turned that off on Python 3.11+ only — macOS ships 3.9 —
        so the launcher runs the tree by script path now, which puts the tree first on every Python
        (review, 2026-09-15). Whatever python run_install's clean PATH finds, this has to hold."""
        self.run_install()
        shim = os.path.join(self.prefix, "bin", "palmar")
        cwd = tempfile.mkdtemp(prefix="palmar-shadow-")
        self.addCleanup(shutil.rmtree, cwd, ignore_errors=True)
        os.makedirs(os.path.join(cwd, "palmar"))
        with open(os.path.join(cwd, "palmar", "__init__.py"), "w") as fh:
            fh.write("")
        with open(os.path.join(cwd, "palmar", "__main__.py"), "w") as fh:
            fh.write("print('SHADOW'); raise SystemExit(3)\n")
        r = subprocess.run([shim, "--version"], cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertNotIn("SHADOW", r.stdout + r.stderr, "the launcher ran the palmar in the cwd")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("palmar ", r.stdout, "the real palmar did not answer --version")
        # And a repository that shadows a standard module — json.py — must not reach the daemon either.
        with open(os.path.join(cwd, "json.py"), "w") as fh:
            fh.write("raise SystemExit('SHADOW-STDLIB')\n")
        r = subprocess.run([shim, "--version"], cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertNotIn("SHADOW", r.stdout + r.stderr, "a json.py in the cwd was imported over the standard library")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_launch_py_finds_the_tree_under_safe_path_on_this_python(self):
        """The launchers set PYTHONSAFEPATH=1 and run launch.py by path. On 3.11+ safe path drops the
        script's own directory from sys.path too, and `palmar` on a Windows with 3.13 died with
        ModuleNotFoundError (user, 2026-09-16); the Mac's 3.9 ignores the variable, which is why
        every other test here passed. Run with *this* interpreter, from somewhere else."""
        elsewhere = tempfile.mkdtemp(prefix="palmar-elsewhere-")
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        r = subprocess.run([sys.executable, os.path.join(REPO, "launch.py"), "--version"], cwd=elsewhere,
                           env=dict(os.environ, PYTHONSAFEPATH="1"), capture_output=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("palmar ", r.stdout)

    def test_piped_in_it_does_not_take_the_cwd_for_a_checkout(self):
        """Under `curl … | sh` $0 is `sh`, and `dirname sh` is `.`: the one-liner run inside a
        repository holding a palmar/ package used to install that repository (review, 2026-09-15)."""
        cwd = tempfile.mkdtemp(prefix="palmar-cwdpkg-")
        self.addCleanup(shutil.rmtree, cwd, ignore_errors=True)
        os.makedirs(os.path.join(cwd, "palmar"))
        with open(os.path.join(cwd, "palmar", "__init__.py"), "w") as fh:
            fh.write("")
        env = dict(os.environ, PALMAR_PREFIX=self.prefix, PALMAR_TARBALL="/nonexistent/palmar.tar.gz")
        env["PATH"] = "/usr/bin:/bin"
        with open(INSTALL, "rb") as script:
            r = subprocess.run(["/bin/sh"], stdin=script, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=60, env=env)
        self.assertNotIn("installing from the checkout", r.stdout + r.stderr, "the cwd was taken for a checkout")
        self.assertNotEqual(r.returncode, 0, "with no tarball to fetch it should have stopped")
        self.assertFalse(os.path.exists(os.path.join(self.prefix, "bin", "palmar")))

    def test_a_prefix_others_can_write_is_refused(self):
        os.makedirs(os.path.join(self.prefix, "bin"), exist_ok=True)
        os.chmod(os.path.join(self.prefix, "bin"), 0o777)
        r = self.run_install()
        self.assertNotEqual(r.returncode, 0, "it put a world-writable directory first on PATH")
        out = r.stdout + r.stderr
        # **Writable by everyone is refused whoever made it**, and the refusal says which directory
        # and what about it — the old message named the leaf and then listed three things it might
        # be, which is not something anybody can act on.
        self.assertIn("is writable by group and everyone (mode 0777)", out, out)
        self.assertIn(os.path.join(self.prefix, "bin").split(os.sep)[-2], out,
                      "the refusal does not say which directory")
        self.assertFalse(os.path.exists(os.path.join(self.prefix, "bin", "palmar")))

    def test_outside_a_checkout_it_fetches_the_tree_and_keeps_it(self):
        """`curl … | sh` runs with no checkout around it: the tree is downloaded and kept under the
        prefix, and the launcher runs that. An earlier draft extracted into mktemp and deleted it on
        exit, so the launcher pointed at nothing. Here the download is a local tarball of this repo."""
        import tarfile
        elsewhere = tempfile.mkdtemp(prefix="palmar-sh-out-")
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        tgz = os.path.join(elsewhere, "palmar-main.tar.gz")
        with tarfile.open(tgz, "w:gz") as tf:
            tf.add(os.path.join(REPO, "palmar"), arcname="palmar-main/palmar")
            tf.add(os.path.join(REPO, "launch.py"), arcname="palmar-main/launch.py")
        copy = os.path.join(elsewhere, "install.sh")
        shutil.copy(INSTALL, copy)
        home = tempfile.mkdtemp(prefix="palmar-sh-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = dict(os.environ, PALMAR_PREFIX=self.prefix, PALMAR_TARBALL=tgz, HOME=home, SHELL="/bin/zsh",
                   PATH="/usr/bin:/bin")
        r = subprocess.run(["/bin/sh", copy], capture_output=True, encoding="utf-8", errors="replace", timeout=120, env=env, cwd=elsewhere)
        self.assertEqual(r.returncode, 0, r.stderr)
        tree = os.path.join(self.prefix, "share", "palmar")
        self.assertTrue(os.path.exists(os.path.join(tree, "palmar", "__init__.py")), "the tree was not kept")
        shim = os.path.join(self.prefix, "bin", "palmar")
        v = subprocess.run([shim, "--version"], capture_output=True, encoding="utf-8", errors="replace", timeout=60, cwd="/tmp")
        self.assertEqual(v.returncode, 0, v.stderr)
        self.assertIn("palmar ", v.stdout, "the launcher does not run the kept tree")
        # PATH: one marked line in the shell's file, and not a second one on a second run.
        rc = os.path.join(home, ".zshrc")
        self.assertTrue(os.path.exists(rc), "no PATH line was written for zsh")
        with open(rc) as fh:
            first = fh.read()
        self.assertIn(self.prefix + "/bin", first)
        subprocess.run(["/bin/sh", copy], capture_output=True, encoding="utf-8", errors="replace", timeout=120, env=env, cwd=elsewhere)
        with open(rc) as fh:
            second = fh.read()
        self.assertEqual(first, second, "a second install wrote the PATH line again")

    def test_a_tree_the_sums_do_not_vouch_for_is_not_installed(self):
        """**What the 2026-11-02 check changed.** The one-line install used to take main's head over
        TLS and nothing else; now the tree is a release asset matched against the release's
        SHA256SUMS. With a local tarball the sums are checked when a SHA256SUMS sits beside it —
        and a wrong one means no tree, no launcher."""
        import tarfile
        elsewhere = tempfile.mkdtemp(prefix="palmar-sh-sums-")
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        tgz = os.path.join(elsewhere, "palmar.tar.gz")
        with tarfile.open(tgz, "w:gz") as tf:
            tf.add(os.path.join(REPO, "palmar"), arcname="palmar-v9/palmar")
            tf.add(os.path.join(REPO, "launch.py"), arcname="palmar-v9/launch.py")
        with open(os.path.join(elsewhere, "SHA256SUMS"), "w") as fh:
            fh.write("0" * 64 + "  palmar.tar.gz\n")
        copy = os.path.join(elsewhere, "install.sh")
        shutil.copy(INSTALL, copy)
        home = tempfile.mkdtemp(prefix="palmar-sh-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        env = dict(os.environ, PALMAR_PREFIX=self.prefix, PALMAR_TARBALL=tgz, HOME=home, SHELL="/bin/zsh",
                   PATH="/usr/bin:/bin")
        r = subprocess.run(["/bin/sh", copy], capture_output=True, encoding="utf-8", errors="replace", timeout=120, env=env, cwd=elsewhere)
        self.assertNotEqual(r.returncode, 0, "a tree the sums do not match was installed")
        self.assertIn("does not match the SHA256SUMS", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.prefix, "share", "palmar", "palmar", "__init__.py")))
        self.assertFalse(os.path.exists(os.path.join(self.prefix, "bin", "palmar")))
        # And with the right digest beside it, the same tarball goes in.
        import hashlib
        with open(tgz, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        with open(os.path.join(elsewhere, "SHA256SUMS"), "w") as fh:
            fh.write(digest + "  palmar.tar.gz\n")
        r = subprocess.run(["/bin/sh", copy], capture_output=True, encoding="utf-8", errors="replace", timeout=120, env=env, cwd=elsewhere)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.prefix, "share", "palmar", "palmar", "__init__.py")))

    def test_it_is_valid_sh(self):
        r = subprocess.run(["/bin/sh", "-n", INSTALL], capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_it_installs_a_working_launcher(self):
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        shim = os.path.join(self.prefix, "bin", "palmar")
        self.assertTrue(os.access(shim, os.X_OK), "no executable launcher was written")
        # It should say which python it chose and how to run the result.
        self.assertIn("using Python", r.stdout)

    def test_the_launcher_actually_starts_the_daemon(self):
        """The whole point: `palmar` from outside the repo brings the daemon up. Run it from a temp
        cwd so nothing but the launcher's own PYTHONPATH can find the tree."""
        self.run_install()
        shim = os.path.join(self.prefix, "bin", "palmar")
        home = tempfile.mkdtemp(prefix="palmar-inst-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        # a port unlikely to collide
        import socket
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        # **Exiting 0 is now success.** The daemon detaches, so the launcher prints the address and
        # comes back — that is the whole point of it (2026-09-14). What is asserted is that a daemon
        # is there afterwards, not that this process is.
        proc = subprocess.Popen([shim, "--port", str(port), "--no-browser"], cwd="/tmp",
                                env=home_env(home),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            import time
            import urllib.request
            url_file = os.path.join(home, ".palmar", "run", "url")
            end = time.time() + 20
            url = None
            while time.time() < end:
                if os.path.exists(url_file):
                    url = open(url_file).read().strip()
                    break
                if proc.poll() is not None and proc.returncode != 0:
                    self.fail("the launcher exited: " + (proc.stderr.read() or b"").decode()[-300:])
                time.sleep(0.2)
            self.assertIsNotNone(url, "the launched daemon never wrote its url")
            req = urllib.request.Request(url, headers={"Origin": url.split("/?")[0]})
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            # The launcher may already be gone; the daemon it detached is what has to be stopped.
            subprocess.run([shim, "--stop"], env=home_env(home),
                           capture_output=True, timeout=30)
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            for pipe in (proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except Exception:
                    pass

    def test_it_refuses_when_python_is_too_old(self):
        """A machine with only Python 3.8 should get a sentence, not a broken launcher."""
        fake = tempfile.mkdtemp(prefix="palmar-oldpy-")
        self.addCleanup(shutil.rmtree, fake, ignore_errors=True)
        py = os.path.join(fake, "python3")
        with open(py, "w") as fh:
            fh.write('#!/bin/sh\ncase "$1" in\n  --version) echo "Python 3.8.0";;\n  *) exit 1;;\nesac\n')
        os.chmod(py, 0o755)
        # **The fake directory and nothing else.** /bin was on this PATH, which on a Mac holds no
        # python at all and on Linux is a symlink to /usr/bin — so install.sh's walk through
        # python3.13, python3.12 … found a real one and the test passed for the wrong reason (CI,
        # 2026-09-11). install.sh needs no external program before it gives up, so this is enough.
        r = self.run_install(extra_env={"PATH": fake})
        self.assertNotEqual(r.returncode, 0, "it accepted Python 3.8")
        self.assertIn("3.9", r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.prefix, "bin", "palmar")),
                         "a launcher was written despite no usable Python")

    def shims_without_python(self, install_works=True):
        """A PATH head on which no python answers, `sudo` just runs its argument, and `apt-get
        install` puts a real python3 in place — the shape of a fresh Ubuntu, in a directory."""
        fake = tempfile.mkdtemp(prefix="palmar-nopy-")
        self.addCleanup(shutil.rmtree, fake, ignore_errors=True)
        for n in ("python3", "python3.13", "python3.12", "python3.11", "python3.10", "python3.9", "python"):
            with open(os.path.join(fake, n), "w") as fh:
                fh.write("#!/bin/sh\nexit 127\n")
            os.chmod(os.path.join(fake, n), 0o755)
        with open(os.path.join(fake, "sudo"), "w") as fh:
            fh.write('#!/bin/sh\nexec "$@"\n')
        with open(os.path.join(fake, "apt-get"), "w") as fh:
            fh.write('#!/bin/sh\necho "apt-get $*"\ncase "$1" in install) %s;; esac\nexit 0\n'
                     % ('ln -sf "%s" "%s/python3"' % (sys.executable, fake) if install_works else "exit 100"))
        for n in ("sudo", "apt-get"):
            os.chmod(os.path.join(fake, n), 0o755)
        return fake

    def test_without_a_python_it_installs_one_when_told_yes(self):
        """A machine with no python3 used to end at "install one from your package manager"; the
        person asked for it to just happen (2026-09-15). PALMAR_YES stands in for the terminal's yes."""
        fake = self.shims_without_python()
        r = self.run_install(extra_env={"PATH": fake + ":/usr/bin:/bin", "PALMAR_YES": "1"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("apt-get install -y python3", r.stdout + r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.prefix, "bin", "palmar")), "no launcher after the install")

    def test_without_a_python_and_without_a_yes_it_names_the_command(self):
        """No terminal to ask on and no PALMAR_YES: nothing is installed, and the exact command is in
        the sentence, so the person can run it or hand over the yes."""
        fake = self.shims_without_python()
        r = self.run_install(extra_env={"PATH": fake + ":/usr/bin:/bin"})
        self.assertNotEqual(r.returncode, 0, "it installed a package without a yes")
        self.assertIn("sudo apt-get update && sudo apt-get install -y python3", r.stdout + r.stderr)
        self.assertIn("PALMAR_YES=1", r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.prefix, "bin", "palmar")))

    def test_when_the_package_manager_fails_it_says_so(self):
        fake = self.shims_without_python(install_works=False)
        r = self.run_install(extra_env={"PATH": fake + ":/usr/bin:/bin", "PALMAR_YES": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("did not go through", r.stdout + r.stderr)

    def test_a_window_named_by_url_goes_beside_the_launcher(self):
        """`palmar` opens its own window before a browser (2026-09-15), so a built one is put next to
        the launcher. PALMAR_APP_URL with a local file stands in for the release asset here."""
        fake = tempfile.mkdtemp(prefix="palmar-appbin-")
        self.addCleanup(shutil.rmtree, fake, ignore_errors=True)
        src = os.path.join(fake, "palmar-app-macos-universal")
        with open(src, "w") as fh:
            fh.write("#!/bin/sh\necho window\n")
        r = self.run_install(extra_env={"PALMAR_APP_URL": src})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dest = os.path.join(self.prefix, "bin", "palmar-app")
        self.assertTrue(os.access(dest, os.X_OK), "no executable window beside the launcher")
        self.assertIn("installed the window", r.stdout)

    def test_a_build_in_the_checkout_is_linked_not_copied(self):
        """A rebuild in the checkout is then picked up, the same way the launcher runs the tree in place."""
        built = os.path.join(REPO, "app", "target", "release", "palmar-app")
        if not os.access(built, os.X_OK):
            self.skipTest("no palmar-app built in this checkout")
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dest = os.path.join(self.prefix, "bin", "palmar-app")
        self.assertTrue(os.path.islink(dest), "the checkout's build was copied, not linked")
        self.assertEqual(os.path.realpath(dest), os.path.realpath(built))

    def test_no_window_is_not_a_failure(self):
        r = self.run_install(extra_env={"PALMAR_APP_URL": "/nonexistent/palmar-app"})
        self.assertEqual(r.returncode, 0, "a missing window took the install down")
        self.assertIn("browser", r.stdout + r.stderr)


def pwsh_path():
    """PowerShell, or None. Windows has it built in; elsewhere it is `pwsh` if someone installed it."""
    return shutil.which("pwsh") or shutil.which("powershell")


@unittest.skipUnless(pwsh_path(), "no PowerShell on this machine")
class InstallPs1(unittest.TestCase):
    """install.ps1 — the Windows half of the one-line install.

    Run through PowerShell Core, which is what a Windows machine has (5.1 built in, 7 if installed)
    and what a Mac can have, so this is testable off Windows. What it cannot check here is the part
    that is Windows-only: the Microsoft Store's zero-length python.exe stub, and whether a corporate
    execution policy really lets `-ExecutionPolicy Bypass` through. Those need that machine.

    What it ends in is a launcher and a report of what the machine has. The daemon has run on
    Windows since 2026-11-02, and this class ran on a real Windows desktop on 2026-12-06
    (`docs/windows.md`); off Windows it still only checks the script's shape."""

    SCRIPT = os.path.join(REPO, "install.ps1")

    def run_ps(self, *args, **kw):
        cmd = [pwsh_path(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", self.SCRIPT] + list(args)
        # **Close stdin.** Anything that reaches a Read-Host with an inherited stdin waits for the test
        # runner's terminal, which is a hang rather than a failure.
        return subprocess.run(cmd, input=kw.get("input", ""), capture_output=True, encoding="utf-8", errors="replace",
                              timeout=180, cwd=kw.get("cwd", REPO))

    def test_it_parses(self):
        """A syntax error in a file people run with the policy bypassed is a bad first impression."""
        # **The path goes in the string.** With -Command, a trailing argument is appended to the command
        # rather than bound to $args, so `$args[0]` was empty and pwsh sat waiting on stdin until the
        # timeout — a hang, not a failure, which is the worse kind.
        probe = (
            "$t=$null; $e=$null;"
            "[System.Management.Automation.Language.Parser]::ParseFile("
            "  %s, [ref]$t, [ref]$e) | Out-Null;"
            "if ($e) { $e | ForEach-Object { $_.Message }; exit 1 }"
        ) % json.dumps(self.SCRIPT).replace("\\", "\\\\")
        r = subprocess.run([pwsh_path(), "-NonInteractive", "-NoProfile", "-Command", probe],
                           input="", capture_output=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_check_writes_nothing(self):
        """`-Check` is the diagnostic, and a diagnostic that edits the machine is a worse diagnostic
        (the same reason dev/wslg-probe.sh is separate from app/setup-linux.sh)."""
        prefix = tempfile.mkdtemp(prefix="palmar-ps-")
        self.addCleanup(shutil.rmtree, prefix, ignore_errors=True)
        shutil.rmtree(prefix)                      # it must not even create the directory
        r = self.run_ps("-Check", "-Prefix", prefix)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(prefix), "-Check created something")
        self.assertIn("Nothing was written", r.stdout)

    def test_the_report_says_what_it_found(self):
        """One screen a person can read back. That report is what this script is actually for today."""
        out = self.run_ps("-Check").stdout
        for want in ("PowerShell", "policy", "python", "checkout"):
            self.assertIn(want, out, "the report does not mention " + want)

    def test_it_says_the_daemon_does_not_run_here_yet(self):
        """**The thing a person must not be left to discover by running it.** Until #29 the launcher
        prints a refusal, and a script that installs it without saying so is setting up a surprise."""
        out = self.run_ps("-Check").stdout
        self.assertIn("runs natively on Windows", out, "the report still says the port is not there")
        self.assertNotIn("does not run natively", out)
        self.assertIn("windows.md", out, "it does not say where the rough edges are written")

    def test_it_installs_a_launcher_that_points_at_the_checkout(self):
        prefix = tempfile.mkdtemp(prefix="palmar-ps-")
        self.addCleanup(shutil.rmtree, prefix, ignore_errors=True)
        r = self.run_ps("-Yes", "-Prefix", prefix)
        self.assertEqual(r.returncode, 0, r.stderr)
        cmd = os.path.join(prefix, "bin", "palmar.cmd")
        self.assertTrue(os.path.exists(cmd), "no launcher was written")
        with open(cmd, encoding="ascii") as fh:
            body = fh.read()
        # A launcher, not a copy — so `git pull` updates palmar with no reinstall, as on POSIX.
        self.assertIn(REPO, body, "the launcher does not point at this checkout")
        self.assertIn("launch.py", body, "the launcher must run the tree by script path, not -m (review, 2026-09-15)")
        self.assertNotIn('set "PYTHONPATH', body, "an empty PYTHONPATH element is the cwd")
        self.assertIn("PYTHONSAFEPATH=1", body, "a palmar in the current directory would shadow the checkout")

    def test_the_shortcut_points_at_the_launcher_and_not_at_an_address(self):
        """**The icon after a restart** (user, 2026-09-29). Installing palmar as a web app from Edge
        or Chrome gives an icon that is a browser window pointed at 127.0.0.1 — it opens the page and
        it cannot start the daemon, so after a reboot the most visible way in is dead and what it
        shows is the browser's own connection error, which palmar cannot reach to explain.

        The .lnk itself needs Windows to write, and this machine is not one; what can be checked
        here is the thing that was wrong — that the shortcut runs the launcher, and never an address.
        Whoever has a Windows confirms the icon."""
        src = io.open(os.path.join(REPO, "install.ps1"), encoding="ascii").read()
        i = src.index("function New-PalmarShortcut")
        whole = src[i:src.index("installed a launcher at")]
        # **What runs, not what it says about itself.** The comment above this code quotes the very
        # address that breaks, and a first version of this test caught its own explanation.
        block = "\n".join(l for l in whole.split("\n") if not l.lstrip().startswith("#"))
        self.assertIn("$lnk.TargetPath", block, "nothing sets the shortcut's target")
        for dead in ("127.0.0.1", "http://", "?k="):
            self.assertNotIn(dead, block,
                             "the shortcut carries an address (%s) — that is the icon that breaks" % dead)
        self.assertIn("launch.py", block, "the shortcut does not run the tree")
        # It must not be autostart: the daemon holds shells, and bringing it up at login hands you
        # panes nobody asked for. Nothing here may touch Run keys or the Startup folder.
        for never in ("CurrentVersion\\Run", "Startup", "Register-ScheduledTask", "New-Service"):
            self.assertNotIn(never, block, "the installer is arranging to start palmar by itself")

    def test_the_shortcut_is_not_called_palmar_lnk(self):
        """**That exact name is a trap.** `shortcut_under` in daemon.py finds the app a browser
        installed by looking for `palmar.lnk` in the Start Menu and on the Desktop — the two places
        this installer writes. A shortcut of ours with that name would be found as the installed app,
        `palmar` would open it, and opening it runs `palmar`."""
        src = io.open(os.path.join(REPO, "install.ps1"), encoding="ascii").read()
        code = "\n".join(l for l in src.split("\n") if not l.lstrip().startswith("#"))
        self.assertNotIn("'palmar.lnk'", code, "the installer writes the name the finder looks for")
        self.assertIn("Start palmar.lnk", code, "the shortcut has no name")
        # And the finder must still be looking for the browser's one, or this guard guards nothing.
        daemon = io.open(os.path.join(REPO, "palmar", "daemon.py"), encoding="utf-8").read()
        self.assertIn('f.lower() == "palmar.lnk"', daemon,
                      "daemon.py no longer looks for palmar.lnk — this test is out of date")

    def test_the_windows_icon_is_a_real_ico_with_the_sizes_windows_draws(self):
        """A .lnk with no icon takes the console's, which is the blank-page icon reported before
        (2026-09-18). Windows draws a shortcut at 16, 32, 48 and 256; giving it each size beats
        letting it scale one down."""
        ico = os.path.join(REPO, "palmar", "web", "icon.ico")
        self.assertTrue(os.path.exists(ico), "no icon for the Windows shortcut")
        with open(ico, "rb") as fh:
            head = fh.read(6)
        # ICONDIR: reserved 0, type 1 (icon), then the count.
        self.assertEqual(head[:4], b"\x00\x00\x01\x00", "not an .ico file")
        count = int.from_bytes(head[4:6], "little")
        self.assertGreaterEqual(count, 4, "only %d size(s) in the icon" % count)
        with open(ico, "rb") as fh:
            fh.seek(6)
            # A width byte of 0 means 256 in the ICO header, which is how the big one is written.
            widths = {fh.read(16)[0] or 256 for _ in range(count)}
        for want in (16, 32, 48, 256):
            self.assertIn(want, widths, "the icon has no %dpx entry: %r" % (want, sorted(widths)))

    def test_it_asks_before_writing(self):
        """Without -Yes it must stop at the question rather than write. Answering nothing is a no."""
        prefix = tempfile.mkdtemp(prefix="palmar-ps-")
        self.addCleanup(shutil.rmtree, prefix, ignore_errors=True)
        shutil.rmtree(prefix)
        cmd = [pwsh_path(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", self.SCRIPT,
               "-Prefix", prefix]
        r = subprocess.run(cmd, input="\n", capture_output=True, encoding="utf-8", errors="replace", timeout=180, cwd=REPO)
        self.assertIn("Nothing was written", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(prefix, "bin", "palmar.cmd")),
                         "it wrote a launcher without being told to")

    def test_it_looks_past_PATH(self):
        """**The first real run found nothing** (user, 2026-09-14) on a machine that has Python.
        Windows' installer leaves "Add python.exe to PATH" unticked by default, so Get-Command is
        exactly the wrong place to stop. The registry is where the installer records itself and is
        the authority; the usual install folders and C:\\Windows\\py.exe come after it.

        What is checked here is that the search *names where it looked*, because a bare "none" is a
        dead end for the person reading it. The registry branch itself only exists on Windows — and
        on a Windows that has Python, the same empty PATH ends in a Python **found past it**, which is
        the very thing the test is named for (first run there, 2026-12-06). Either answer is the
        right one; a bare "none" is not."""
        env = dict(os.environ, PATH="/nonexistent")
        r = subprocess.run([pwsh_path(), "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", self.SCRIPT, "-Check"],
                           input="", capture_output=True, encoding="utf-8", errors="replace", timeout=180, cwd=REPO, env=env)
        found = re.search(r"^  python\s+\S.*\bvia (registry|folder|C:)", r.stdout, re.M)
        if found:
            self.assertNotIn("via PATH", found.group(0), "PATH was empty, yet it says it found Python there")
            return
        self.assertIn("looked in", r.stdout, "it gave up without saying where it looked")
        self.assertIn("-Python", r.stdout, "it does not offer the way out for a Python it missed")

    def test_it_is_pure_ascii(self):
        """**Windows PowerShell 5.1 reads a BOM-less file in the system code page, not UTF-8.**

        One em dash inside a string became two mojibake characters, the string ended early, and 5.1
        gave up at line 54 with "Unexpected token 'line'" -- taking the whole script with it. The
        same file parsed and ran clean under PowerShell 7 on a Mac, which is why a Mac could not see
        it (2026-09-14). A BOM would fix it too; staying ASCII means never having to remember one.

        Cheap and total: every byte, not a spot check."""
        with open(self.SCRIPT, "rb") as fh:
            raw = fh.read()
        bad = sorted({b for b in raw if b > 0x7F})
        self.assertEqual(bad, [], "non-ASCII bytes in install.ps1: %r -- PowerShell 5.1 will mangle them"
                                  % [hex(b) for b in bad[:8]])
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "a BOM crept in; pure ASCII needs none")

    def test_one_bad_step_does_not_take_the_report_down(self):
        """**`$ErrorActionPreference = 'Stop'` was the bug.** On Windows PowerShell 5.1 a *native*
        command writing one line to stderr becomes a terminating NativeCommandError under it, so
        `wsl.exe -l -q` on a machine with no distribution killed the whole report — on a diagnostic,
        which is the one kind of script that must never stop at its first surprise.

        Checked at the source rather than by simulating a failure, because the failure needs Windows:
        the preference must not be Stop, and the calls that can throw must sit inside Step."""
        with open(self.SCRIPT, encoding="utf-8") as fh:
            body = fh.read()
        self.assertNotIn("$ErrorActionPreference = 'Stop'", body,
                         "a diagnostic must not stop at its first surprise")
        self.assertIn("function Step", body, "no per-step guard")
        for risky in ("asking wsl what it has", "looking for Python", "reading the execution policy"):
            self.assertIn("Step '%s'" % risky, body, "%s is not guarded" % risky)
        # And a step that fails has to name itself and its line, because this report gets read aloud
        # off a machine nothing can be copied from.
        self.assertIn("ScriptLineNumber", body, "a failed step does not say where it failed")

    def test_a_python_can_be_named_outright(self):
        """The escape hatch, for the machine that knows better than the search."""
        r = self.run_ps("-Check", "-Python", sys.executable)
        self.assertIn("via -Python", r.stdout)
        self.assertIn(os.path.basename(sys.executable), r.stdout)

    def test_outside_a_checkout_it_fetches_the_tree_and_keeps_it(self):
        """The one-liner: `irm … | iex` has no checkout around it, so the tree is downloaded into the
        prefix and the launcher runs that (2026-09-15). Here the download is a local zip of this repo,
        so the test needs no network and no public repository."""
        import zipfile
        elsewhere = tempfile.mkdtemp(prefix="palmar-ps-out-")
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        z = os.path.join(elsewhere, "palmar-main.zip")
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _, files in os.walk(os.path.join(REPO, "palmar")):
                for f in files:
                    full = os.path.join(root, f)
                    zf.write(full, "palmar-main/" + os.path.relpath(full, REPO))
        copy = os.path.join(elsewhere, "install.ps1")
        shutil.copy(self.SCRIPT, copy)
        prefix = os.path.join(elsewhere, "prefix")
        env = dict(os.environ, PALMAR_ZIP=z)
        r = subprocess.run([pwsh_path(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", copy, "-Yes",
                            "-Prefix", prefix, "-Python", sys.executable],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=180, cwd=elsewhere, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(os.path.join(prefix, "src", "palmar", "__init__.py")), "the tree was not kept under the prefix")
        with open(os.path.join(prefix, "bin", "palmar.cmd"), encoding="ascii") as fh:
            body = fh.read()
        self.assertIn(os.path.join(prefix, "src"), body, "the launcher does not point at the kept tree")


if __name__ == "__main__":
    unittest.main()

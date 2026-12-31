"""The Mac window and menu bar icon, seen from Python: a fake shell at the other end of two pipes.
Also the parts of the Mac build that can be checked on any OS."""
import json
import os
import plistlib
import shutil
import subprocess
import sys
import threading
import time

import pytest

from netpoke.gui import macshell

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC = os.path.join(REPO, "release", "mac")


def wait(cond, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class App:
    def __init__(self):
        self.calls = []

    def open_or_focus(self):
        self.calls.append("open")

    def shutdown(self, stop_sessions=True):
        self.calls.append(("shutdown", stop_sessions))


class Link:
    """The shell's side."""

    def __init__(self):
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.to_python = os.fdopen(in_w, "wb", buffering=0)
        self.from_python = os.fdopen(out_r, "rb")
        self.shell = macshell.Shell(os.fdopen(in_r, "r"), os.fdopen(out_w, "w"))
        self.app = App()
        self.thread = threading.Thread(target=self.shell.run, args=(self.app,), daemon=True)
        self.thread.start()

    def get(self):
        return json.loads(self.from_python.readline())

    def say(self, **message):
        self.to_python.write(json.dumps(message).encode() + b"\n")


@pytest.fixture
def link(monkeypatch):
    monkeypatch.setattr(macshell, "_current", None)
    x = Link()
    yield x
    x.to_python.close()
    x.thread.join(5)
    assert not x.thread.is_alive()


def make_tray(done):
    state = {"on": False}

    def menu():
        return [("Open Netpoke", None), ("Turn off" if state["on"] else "Turn on", lambda: done.append("toggle")),
                None, ("Quit", None)]
    return macshell.Tray(None, menu), state


def test_window_lives_until_the_shell_says_it_is_closed(link):
    assert macshell.current() is link.shell
    assert link.shell.focus() is False
    win = link.shell.window("http://127.0.0.1:5/#n=x", (480, 680))
    m = link.get()
    assert (m["cmd"], m["url"], m["width"], m["height"]) == ("open", "http://127.0.0.1:5/#n=x", 480, 680)
    assert win.poll() is None
    assert link.shell.focus() is True and link.get() == {"cmd": "focus"}
    link.say(event="closed", id=m["id"])
    assert wait(lambda: win.poll() == 0)
    assert link.shell.focus() is False
    win.terminate()                                     # nothing left to close: nothing sent
    link.shell.window("http://127.0.0.1:5/", (1, 1)).terminate()
    assert [link.get()["cmd"], link.get()["cmd"]] == ["open", "close"]


def test_late_news_about_an_old_window_does_not_close_the_new_one(link):
    one = link.shell.window("u", (1, 1))
    two = link.shell.window("u", (1, 1))
    assert one.poll() == 0 and two.poll() is None
    link.say(event="closed", id=one.id)
    link.say(event="reopen")
    assert wait(lambda: link.app.calls == ["open"])     # so "closed" was handled
    assert two.poll() is None
    link.say(event="closed")                            # without a number: the one there is
    assert wait(lambda: two.poll() == 0)


def test_choose(link):
    got = []
    for path in ("/Applications/Caf\u00e9 \U0001f600.app", "", None):
        t = threading.Thread(target=lambda: got.append(link.shell.choose()))
        t.start()
        m = link.get()
        assert m["cmd"] == "choose"
        link.say(event="chosen", id=m["id"] + 99, path="/wrong")
        link.say(event="chosen", id=m["id"], path=path)
        t.join(5)
    assert got == ["/Applications/Caf\u00e9 \U0001f600.app", "", ""]


def test_choose_ends_when_the_shell_dies(link):
    got = []
    t = threading.Thread(target=lambda: got.append(link.shell.choose()))
    t.start()
    link.get()
    link.to_python.close()
    t.join(5)
    assert got == [""] and link.shell.choose() == ""


def test_tray(link):
    done = []
    tray, state = make_tray(done)
    assert tray.start()
    assert link.get() == {"cmd": "status", "on": False, "tip": "Netpoke is off", "toggle": "Turn on"}
    tray.update(False, "Netpoke is off")                # no change: silent
    state["on"] = True
    tray.update(True, "Netpoke is on")
    assert link.get() == {"cmd": "status", "on": True, "tip": "Netpoke is on", "toggle": "Turn off"}
    tray.balloon("T", "caf\u00e9")
    assert link.get() == {"cmd": "balloon", "title": "T", "text": "caf\u00e9"}
    link.say(event="menu", item="toggle")
    link.say(event="menu", item="open")
    assert wait(lambda: done == ["toggle"] and link.app.calls == ["open"])
    tray.stop()
    assert link.get() == {"cmd": "quit"}


def test_tray_needs_a_shell(monkeypatch):
    monkeypatch.setattr(macshell, "_current", None)
    assert make_tray([])[0].start() is False


def test_quit_and_a_dead_shell_turn_everything_off_once(link):
    link.say(event="menu", item="quit")
    link.say(event="menu", item="quit")
    link.to_python.close()
    link.thread.join(5)
    assert wait(lambda: link.app.calls)
    time.sleep(0.1)
    assert link.app.calls == [("shutdown", True)]


def test_shell_gone_while_we_write(link):
    win = link.shell.window("u", (1, 1))
    link.from_python.close()
    assert link.shell.send(cmd="focus") is False
    assert win.poll() == 0 and link.shell.focus() is False
    win.terminate()
    assert make_tray([])[0].start() is False


def test_split_lines_and_rubbish(link):
    for part in (b'{"event": "reo', b'pen"}\nnot json\n[1]\n"x"\n{}\n{"event": "new"}\n{"event": "menu"}\n\n',
                 b'{"event": "reopen"}\n{"event": '):
        link.to_python.write(part)
        time.sleep(0.02)
    assert wait(lambda: link.app.calls == ["open", "open"])


def test_long_messages_from_many_threads_stay_whole(link):
    text = "x" * 200_000                                # more than a pipe holds
    threads = [threading.Thread(target=link.shell.send, kwargs={"cmd": "balloon", "text": text}) for _ in range(5)]
    for t in threads:
        t.start()
    assert all(link.get()["text"] == text for _ in threads)


def test_python_exits_cleanly_while_the_reader_waits():
    code = ("import sys, threading, time\nfrom netpoke.gui import macshell\n"
            "s = macshell.Shell(sys.stdin, sys.stdout)\n"
            "threading.Thread(target=s.run, args=(None,), daemon=True).start()\ntime.sleep(0.2)\n")
    p = subprocess.Popen([sys.executable, "-c", code], cwd=REPO, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p.wait(20) == 0 and p.stderr.read() == b""   # its stdin was open all the time
    for f in (p.stdin, p.stdout, p.stderr):
        f.close()


# ---------------------------------------------------------------------------- the build

def test_info_plist():
    with open(os.path.join(MAC, "Info.plist"), "rb") as fh:
        info = plistlib.loads(fh.read().replace(b"@VERSION@", b"1.2.3"))
    assert info["CFBundleIdentifier"] == "io.github.quadius.netpoke"
    assert info["CFBundleVersion"] == info["CFBundleShortVersionString"] == "1.2.3"
    assert info["LSUIElement"] is True and info["LSMinimumSystemVersion"] == "12.0"


def test_iconset(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(MAC)
    import make_iconset
    monkeypatch.setattr(make_iconset, "SIZES", (16, 32))        # the large ones take seconds
    make_iconset.main(str(tmp_path))
    sizes = {p.name: int.from_bytes(p.read_bytes()[16:20], "big") for p in tmp_path.iterdir()}
    assert sizes == {"icon_16x16.png": 16, "icon_16x16@2x.png": 32, "icon_32x32.png": 32, "icon_32x32@2x.png": 64}


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_build_script_is_valid_shell():
    subprocess.run(["bash", "-n", os.path.join(MAC, "build-app.sh")], check=True)


def test_shell_and_python_know_the_same_messages():
    with open(os.path.join(MAC, "Netpoke.swift"), encoding="utf-8") as fh:
        swift = fh.read()
    for cmd in ("open", "focus", "close", "status", "balloon", "choose", "quit"):
        assert f'case "{cmd}":' in swift
    for event in ("closed", "menu", "reopen", "chosen"):
        assert f'"event": "{event}"' in swift


def test_title_bar_follows_the_chosen_theme():
    link = Link()
    link.shell.theme("dark")
    assert link.get() == {"cmd": "theme", "value": "dark"}

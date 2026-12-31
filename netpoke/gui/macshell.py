"""The window and the menu bar icon on a Mac: both belong to Netpoke.app's own small program
(release/mac/Netpoke.swift), which starts this Python and stays its parent.

They talk in lines of JSON over our stdin and stdout:

    to the shell    {"cmd": "open", "url", "width", "height", "id"}   {"cmd": "focus"}   {"cmd": "close"}
                    {"cmd": "status", "on", "tip", "toggle"}          {"cmd": "balloon", "title", "text"}
                    {"cmd": "choose", "id"}                           {"cmd": "quit"}
    from the shell  {"event": "closed", "id"}    {"event": "reopen"}    {"event": "chosen", "id", "path"}
                    {"event": "menu", "item": "open" | "toggle" | "quit"}

The end of our stdin means the shell is gone: then everything is turned off and put back.
"""
import json
import os
import threading

_current = None


def current():
    """The shell this app was started by, or None."""
    return _current


def _later(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


class Window:
    """One window, with what the app uses of a subprocess.Popen."""

    def __init__(self, shell, wid):
        self.shell, self.id = shell, wid
        self._closed = threading.Event()

    def poll(self):
        return 0 if self._closed.is_set() or self.shell.gone else None

    def terminate(self):
        if self.poll() is None:
            self._closed.set()
            self.shell.send(cmd="close")


class Shell:
    """stdin, stdout: open files (or anything with a fileno)."""

    def __init__(self, stdin, stdout):
        global _current
        self._files = stdin, stdout             # kept open as long as we use their numbers
        self._in, self._out = stdin.fileno(), stdout.fileno()
        self._lock = threading.Lock()
        self._ids = 0
        self._window = None
        self._choices = {}                      # id -> [event, path]
        self._ending = threading.Lock()
        self.tray = None
        self.gone = False
        _current = self

    # ---------------------------------------------------------------- called from any thread

    def send(self, **message):
        """False if the shell is gone."""
        data = json.dumps(message).encode() + b"\n"
        with self._lock:
            try:
                while data and not self.gone:
                    data = data[os.write(self._out, data):]
            except OSError:
                self.gone = True
        return not self.gone

    def _next_id(self):
        with self._lock:
            self._ids += 1
            return self._ids

    def window(self, url, size):
        """Open the window (in place of one that is still there)."""
        old, win = self._window, Window(self, self._next_id())
        self._window = win
        if old is not None:
            old._closed.set()
        self.send(cmd="open", url=url, width=size[0], height=size[1], id=win.id)
        return win

    def focus(self):
        """Bring the window to the front. False if there is none."""
        win = self._window
        return win is not None and win.poll() is None and self.send(cmd="focus")

    def choose(self):
        """The native "Open" dialog. A path, or "" if cancelled. Waits for the user."""
        cid, choice = self._next_id(), [threading.Event(), ""]
        self._choices[cid] = choice
        if self.send(cmd="choose", id=cid):
            choice[0].wait()
        self._choices.pop(cid, None)
        return choice[1]

    def theme(self, value):
        """"system", "light" or "dark": the window's title bar matches the page."""
        self.send(cmd="theme", value=value)

    # ---------------------------------------------------------------- the reader

    def run(self, app):
        """Act on what the shell says, until it is gone. Blocks: the app gives it a thread."""
        for line in self._lines():
            try:
                message = json.loads(line)
                event = message["event"]
            except (ValueError, KeyError, TypeError):
                continue
            self._handle(app, event, message)
        self.gone = True
        for choice in list(self._choices.values()):
            choice[0].set()
        self._end(app)

    def _lines(self):
        # os.read, not the file object: a thread waiting inside a buffered stdin makes Python
        # abort when it exits.
        rest = b""
        while True:
            try:
                data = os.read(self._in, 65536)
            except OSError:
                return
            if not data:
                return
            *lines, rest = (rest + data).split(b"\n")
            yield from lines

    def _handle(self, app, event, message):
        item = message.get("item")
        if event == "closed":
            win = self._window
            if win is not None and message.get("id", win.id) == win.id:
                win._closed.set()
        elif event == "chosen":
            choice = self._choices.get(message.get("id"))
            if choice:
                choice[1] = message.get("path") or ""
                choice[0].set()
        elif event == "reopen" or (event, item) == ("menu", "open"):
            _later(app.open_or_focus)
        elif (event, item) == ("menu", "toggle"):
            if self.tray is not None:
                _later(self.tray.toggle)
        elif (event, item) == ("menu", "quit"):
            _later(self._end, app)

    def _end(self, app):
        """Quit from the menu, sign-out and the end of the shell can come together: once is enough."""
        if self._ending.acquire(blocking=False):
            app.shutdown(True)


class Tray:
    """The menu bar icon, with the interface of tray.Tray. The menu itself is in the shell; its second
    line (turn on or off) gets its text and its action from `menu`."""

    def __init__(self, on_open, menu, on_session_end=None):
        self.on_open, self.menu = on_open, menu
        self.shell = None
        self._shown = None

    def start(self):
        self.shell = current()
        if self.shell is None or self.shell.gone:
            return False
        self.shell.tray = self
        self.update(False, "Netpoke is off")
        return not self.shell.gone

    def update(self, on, tip):
        status = {"on": bool(on), "tip": tip, "toggle": self.menu()[1][0]}
        if self.shell is not None and status != self._shown:
            self._shown = status
            self.shell.send(cmd="status", **status)

    def toggle(self):
        self.menu()[1][1]()

    def balloon(self, title, text):
        if self.shell is not None:
            self.shell.send(cmd="balloon", title=title, text=text)

    def stop(self):
        """The app is quitting: the icon goes when this Python has ended."""
        if self.shell is not None:
            self.shell.tray = None
            self.shell.send(cmd="quit")

"""The desktop app on a Mac, on any OS: maclaunch, macproc, macproxy and the native shell are fakes.
The last part shows the real page in a headless Chromium, if there is one, and reads its words."""
import base64
import glob
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import netpoke  # noqa: E402
import netpoke.gui  # noqa: E402
from netpoke.gui import catalog, checks, desktop, icons, mac, sessions  # noqa: E402
from netpoke.gui.server import EVERYTHING, App, serve  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Mac paths and file modes")
FORBIDDEN = re.compile(r"\b(?:Windows|PCs?|Explorer|clock|Start menu|registry|\.exe)\b|\.exe\b")
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def clean(value):
    """Fails if a text a person may read has a word that has no place on a Mac."""
    found = FORBIDDEN.search(value if isinstance(value, str) else json.dumps(value))
    assert not found, (found.group(0), value)
    return value


def bundle(folder, name, info=None, icon=False):
    path = folder / (name + ".app")
    (path / "Contents" / "MacOS").mkdir(parents=True)
    (path / "Contents" / "Resources").mkdir()
    prog = path / "Contents" / "MacOS" / name
    prog.write_text("#!/bin/sh\n")
    prog.chmod(0o755)
    (path / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": name, **(info or {})}))
    if icon:
        (path / "Contents" / "Resources" / "AppIcon.icns").write_bytes(b"icns")
    return str(path)


class FakeProxy:
    live = False

    def __init__(self, sd, net=None):
        self.backup = os.path.join(sd, "mac-proxy-backup.json")

    def holder(self):
        return 4242 if self.live else None

    def notes(self):
        return []

    def leftover(self):
        return os.path.exists(self.backup) and not self.live

    def recover(self, others=False):
        if not os.path.exists(self.backup):
            return False
        os.unlink(self.backup)
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A Mac with a few apps, and what its fakes were asked to do."""
    monkeypatch.setenv("NETPOKE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("NETPOKE_CONFIG", str(tmp_path / "cfg" / "config.json"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(mac, "IS_MAC", True)
    for module in (catalog, checks, desktop, icons, sessions, sys.modules["netpoke.gui.server"]):
        monkeypatch.setattr(module, "IS_WINDOWS", False)
    apps = tmp_path / "Applications"
    apps.mkdir()
    w = types.SimpleNamespace(tmp=tmp_path, agent=None, open=[], bundle=str(tmp_path / "Netpoke.app"), procs=[], apps={
        "safari": bundle(apps, "Safari", icon=True), "chrome": bundle(apps, "Google Chrome", icon=True),
        "steam": bundle(apps, "Steam")})
    chromium = {"google chrome.app"}

    def capture_mode(path, force_system=False):
        if not path.endswith(".app"):
            return "system" if force_system else "env"
        return "flag" if os.path.basename(path).lower() in chromium and not force_system else "system"

    def launch_agent(mode):
        w.agent = mode
    launch = types.ModuleType("netpoke.maclaunch")
    launch.__dict__.update(
        locate=lambda name: w.apps.get(name), capture_mode=capture_mode, CHROMIUM=chromium,
        SINGLE_INSTANCE={"google chrome.app": "Chrome", "steam.app": "Steam"},
        other_instances=lambda key: [7] if key in w.open else [], app_bundle=lambda: w.bundle,
        find_tor=lambda: None, default_apps=lambda: {}, launch_agent=launch_agent, launch_agent_mode=lambda: w.agent, doctor=lambda cfg: print("fine"))
    proxy = types.ModuleType("netpoke.macproxy")
    proxy.MacProxy = FakeProxy
    shell = types.ModuleType("netpoke.gui.macshell")
    w.shell = None
    shell.current = lambda: w.shell
    for package, name, module in ((netpoke, "maclaunch", launch), (netpoke, "macproxy", proxy),
                                  (netpoke.gui, "macshell", shell)):
        monkeypatch.setitem(sys.modules, module.__name__, module)
        monkeypatch.setattr(package, name, module, raising=False)
    from netpoke import macproc
    monkeypatch.setattr(macproc, "processes", lambda: w.procs)
    w.app = App(str(tmp_path / "state"), str(tmp_path / "cfg" / "config.json"), str(tmp_path / "cfg" / "gui.json"))
    w.app._network_domain = lambda: "lab.example.org"
    w.started = []
    w.app.manager.start = lambda spec: w.started.append(spec) or types.SimpleNamespace(id="x")
    return w


# ---------------------------------------------------------------------------- what is offered

def test_state_on_a_mac(world):
    st = clean(world.app.state())
    assert st["platform"] == "mac" and st["power"]["available"] and st["power"]["state"] == "off"
    assert st["relay"] is st["store_apps"] is st["steam_autostart"] is None
    assert [(a["name"], a["scope"]) for a in st["apps"]] == [("Safari", "system"), ("Chrome", "app"), ("Steam", "system")]
    assert st["apps"][0]["key"] == "safari.app" and st["apps"][0]["cmd"] == [world.apps["safari"]]
    assert "the Mac's proxy setting" in st["apps"][0]["scope_text"]


def test_choosing_apps(world):
    tool = world.tmp / "tool"
    tool.write_text("x")
    assert catalog.validate_path(str(tool))                 # not a program
    tool.chmod(0o755)
    assert catalog.validate_path(str(tool)) is None and catalog.validate_path(world.apps["steam"]) is None
    for bad in ("", str(world.tmp), str(world.tmp / "No.app"), "a\0b"):
        assert clean(catalog.validate_path(bad))
    assert catalog.friendly_name("/Applications/Some Tool.app") == "Some Tool"
    assert catalog.nice_name(world.apps["chrome"]) == "Chrome"
    assert catalog.describe("tool", str(tool))["scope"] == "app"
    mine = bundle(world.tmp, "Mine")
    r = world.app.do_add_app({"path": mine + "/"})
    tile = next(t for t in world.app.state()["apps"] if t["id"] == r["id"])
    assert tile["name"] == "Mine" and not tile["missing"] and tile["path"] == mine
    assert world.app.do_add_app({"path": world.apps["safari"]}) == {"id": "safari", "known": True}


def test_open_programs_are_apps_people_opened(world):
    app = bundle(world.tmp, "Notes Tool")
    updater = bundle(world.tmp / "Library", "Updater", {"LSUIElement": True})
    daemon = bundle(world.tmp, "Daemon", {"LSBackgroundOnly": True})
    safari = "/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app"
    world.procs = [(1, app + "/Contents/MacOS/Notes Tool"), (2, app + "/Contents/Helpers/H.app/Contents/MacOS/H"),
                   (3, updater + "/Contents/MacOS/Updater"), (4, daemon + "/Contents/MacOS/Daemon"),
                   (5, "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder"), (6, "/usr/libexec/trustd"),
                   (7, "/Applications/Netpoke.app/Contents/MacOS/Netpoke"), (8, safari + "/Contents/MacOS/Safari")]
    assert desktop.open_programs() == [{"exe": "notes tool.app", "path": app}, {"exe": "safari.app", "path": safari}]
    names = [p["name"] for p in clean(world.app.do_programs({}))["programs"]]
    assert names == ["Chrome", "Notes Tool", "Safari", "Steam"]     # Safari once, by its known place
    assert world.app.do_exclude_app({"path": world.apps["safari"]}) == {"exe": "safari.app"}
    ex = world.app.state()["exclude"]
    assert ex["apps"][0]["name"] == "Safari" and ex["apps"][0]["icon"]
    assert "Safari" not in [p["name"] for p in world.app.do_programs({})["programs"]]


def test_icon_through_sips(world):
    asked = []

    def sips(cmd, **kw):
        asked.append(cmd)
        with open(cmd[cmd.index("--out") + 1], "wb") as fh:
            fh.write(PNG)
    assert mac.icon_png(world.apps["safari"], run=sips) == PNG
    assert asked[0][0] == "/usr/bin/sips" and asked[0][-3].endswith("/AppIcon.icns")
    assert mac.icon_png(world.apps["steam"], run=sips) is None      # it has no icon file
    assert mac.icon_png("/usr/bin/true", run=sips) is None and mac.icon_png(None) is None
    assert mac.icon_png(world.apps["safari"], run=lambda *a, **k: None) is None


# ---------------------------------------------------------------------------- starting

def test_start_asks_in_mac_words(world):
    for b in ({"app_id": "everything"}, {"app_id": "safari"}):
        r = clean(world.app.do_start(b))
        assert r["need_consent"] and "the Mac's proxy setting" in r["scope_text"]
    world.app.do_power({"on": True})
    assert world.started[-1]["hold"]
    world.app.do_start({"app_id": "chrome"})
    assert world.started[-1]["cmd"] == [world.apps["chrome"]] and not world.started[-1]["system"]
    world.open = ["google chrome.app", "steam.app"]
    r = clean(world.app.do_start({"app_id": "chrome"}))
    assert r["need_restart"] and "with your tabs" in r["text"]
    assert "tabs" not in clean(world.app.already_open("steam.app"))
    assert world.app.already_open("safari.app") is None


def test_with_everything_on_an_app_is_opened_as_the_finder_does(world, monkeypatch):
    ran = []
    monkeypatch.setattr(mac, "open_app", ran.append)
    world.app.manager.running = lambda: [types.SimpleNamespace(spec={"hold": True, "name": "All apps"})]
    r = clean(world.app.do_start({"app_id": "safari", "consent": True}))
    assert r["launched"] and ran == [[world.apps["safari"]]]
    monkeypatch.undo()
    cmds = []

    def run(code):
        return lambda cmd, **kw: cmds.append(cmd) or types.SimpleNamespace(returncode=code)
    mac.open_app([world.apps["steam"], "-silent"], run=run(0))
    assert cmds == [["/usr/bin/open", "-a", world.apps["steam"], "--args", "-silent"]]
    with pytest.raises(OSError):
        mac.open_app([world.apps["steam"]], run=run(1))


def test_sign_in_uses_the_launch_agent(world):
    a = world.app
    assert a.state()["signin"] is False
    a.do_signin({"on": True})
    assert world.agent == "background" and a.state()["signin"] is True
    a.do_signin({"on": False})
    assert world.agent is None
    open(FakeProxy(a.sd).backup, "w").close()           # the setting is in use: keep the way back
    a.do_signin({"on": False})
    assert world.agent == "restore" and a.state()["signin"] is False
    world.bundle = None                                 # run from its source: no app to start
    assert a.state()["signin"] is None


def test_leftover_setting_is_offered_and_restored(world, monkeypatch):
    a = world.app
    assert a.do_restore_proxy({}) == {"result": "nothing"}
    open(FakeProxy(a.sd).backup, "w").close()
    monkeypatch.setattr(FakeProxy, "live", True)
    assert not a.state()["leftover_proxy"] and a.do_restore_proxy({}) == {"result": "busy"}
    monkeypatch.setattr(FakeProxy, "live", False)
    assert a.state()["leftover_proxy"]
    clean(checks.run_checks(a.sd, a.cfg_path, "1", None))
    assert a.do_restore_proxy({}) == {"result": "restored"}
    clean(a.state())


def test_report_goes_home_when_downloads_is_refused(world, monkeypatch):
    from netpoke import report
    (world.tmp / "Downloads").mkdir()
    folders = []

    def build(sd, cfg, doctor=None, out_dir=None):
        folders.append(out_dir)
        if out_dir:
            raise PermissionError("Operation not permitted")
        return "/x/report.zip", []
    monkeypatch.setattr(report, "build", build)
    world.app.do_report({})
    job = world.app.jobs["report"]
    for _ in range(100):
        if job.finished:
            break
        time.sleep(0.05)
    assert not job.error and job.result["path"] == "/x/report.zip" and folders[1] is None


# ---------------------------------------------------------------------------- the native shell

def test_window_and_files_go_through_the_shell(world, monkeypatch):
    calls = []
    ended = types.SimpleNamespace(poll=lambda: 0, terminate=lambda: None)
    assert desktop.focus_window("x") is False
    world.shell = types.SimpleNamespace(focus=lambda: calls.append("focus") or True, choose=lambda: world.apps["steam"],
                                        window=lambda url, size: calls.append((url, size)) or ended)
    assert desktop.focus_window("x") is True and desktop.choose_program() == world.apps["steam"]
    assert desktop.open_window("http://127.0.0.1:1/", "x", (480, 680)) is ended
    assert calls == ["focus", ("http://127.0.0.1:1/", (480, 680))]
    world.app.last_poll = time.time()
    assert world.app.window_closed()                    # no waiting for the page's goodbye
    popen = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: popen.append(cmd))
    desktop.reveal("/x/report.zip")
    assert popen == [["/usr/bin/open", "-R", "/x/report.zip"]]


def test_closing_the_window_says_where_netpoke_went(world):
    said, a = [], world.app
    ended = types.SimpleNamespace(poll=lambda: 0)
    a.tray = types.SimpleNamespace(balloon=lambda *t: said.append(t))
    a.window, a.window_closed, a.manager.running = ended, lambda now=None: True, lambda: ["x"]
    a._watch_window(ended)
    assert "menu bar icon" in clean(said[0][1]) and not a.quit_event.is_set()


def test_shell_messages_are_kept_apart_from_prints(world):
    """--shell takes stdin and stdout for the messages: a print must not end up in them."""
    code = ("import sys, types, netpoke.gui as g\n"
            "m = types.ModuleType('netpoke.gui.macshell'); m.Shell = lambda i, o: (i, o)\n"
            "sys.modules[m.__name__] = g.macshell = m\n"
            "from netpoke.gui.__main__ import _shell\n"
            "i, o = _shell(); print('stray', flush=True)\n"
            "o.write(i.readline()); o.flush(); print(repr(sys.stdin.read()))\n")
    r = subprocess.run([sys.executable, "-c", code], input="hello\nmore\n", capture_output=True, text=True, cwd=ROOT,
                       timeout=60)
    assert r.stdout == "hello\n" and r.stderr.split() == ["stray", "''"]


# ---------------------------------------------------------------------------- words

def test_every_text_from_python_reads_right(world):
    a = world.app
    for text in [*catalog.SCOPE_TEXT.values(), EVERYTHING["scope_text"]]:
        clean(mac.say(text).format(name="App") if "{name}" in text else mac.say(text))
    clean(checks.run_checks(a.sd, a.cfg_path, "1", None))
    clean(a.do_relay({}))
    clean(a.do_store_apps({}))
    clean(a.do_prefs({"tor": True}) or {})
    w = sessions.LogWatch()
    clean(w.state("App", 60))
    for message in ("Steam is already open outside netpoke (x)", "Chrome is already open through netpoke (run 1)",
                    "Chrome is already open outside netpoke (browsers may also run in the background)",
                    "x is not installed where netpoke looks", "another netpoke run is using the Mac's proxy setting",
                    "macOS did not accept the proxy setting (a policy or another program may control it)",
                    "--tor needs Tor. Install it with Homebrew", "Tor did not finish connecting", "could not start x: Exec format error",
                    "Steam did not exit within 90 s", "", "something odd about the Windows proxy setting"):
        clean(sessions.explain(message, "App"))
    text = sessions.explain("you did not enter an administrator's password, so netpoke stays off and nothing changed", "x")["text"]
    assert text == "You did not enter an administrator's password, so Netpoke stays off and nothing changed."
    assert sessions.explain("something odd; run: netpoke report", "x")["text"].startswith("Something odd")
    assert sessions.last_message("netpoke: restored the Mac's proxy setting left by an earlier run.\n") == ""
    a.manager.running = lambda: [types.SimpleNamespace(spec={"name": "Safari", "key": "safari.app", "scope": "system"})]
    for spec in ({"key": "steam.app", "scope": "system"}, {"key": "@everything", "hold": True}, {"key": "safari.app"}):
        assert clean(a.manager.conflict(spec))


@pytest.mark.parametrize("spec", [{"hold": True, "name": "All apps", "scope": "system"}, {"name": "Safari", "scope": "system"}])
def test_session_texts(world, spec):
    folder = world.tmp / "s"
    folder.mkdir()
    s = sessions.Session(str(folder), {**spec, "key": "safari.app", "started": time.time()})
    s.alive = lambda: True
    for phase in ("starting", "tor", "restarting", "running", "stopping"):
        (folder / "status.json").write_text(json.dumps({"phase": phase}))
        clean(s.to_dict()["state"])
    s.alive = lambda: False
    for status in ({"phase": "done", "rc": 0}, {"phase": "done", "rc": 0, "app_closed": "left"}, {"phase": "done", "rc": 1},
                   {"phase": "running", "app_pid": 5}):
        (folder / "status.json").write_text(json.dumps(status))
        clean(s.to_dict()["state"])


def test_a_setting_that_could_not_be_put_back_is_not_called_undone(world):
    s = sessions.Session(str(world.tmp), {"hold": True, "name": "All apps", "started": 1.0})
    (world.tmp / "status.json").write_text(json.dumps({"phase": "done", "rc": 1}))
    (world.tmp / "output.txt").write_text("netpoke: the Mac's proxy setting could not be put back (no password). Open Netpoke again\n")
    s.stop_asked, s.alive = True, lambda: False
    state = s.to_dict()["state"]
    assert state["level"] == "failed" and state["detail"].startswith("The Mac's proxy setting could not be put back")


def test_stop_interrupts_a_run_once(world, monkeypatch):
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append(pid))
    s = sessions.Session(str(world.tmp), {})
    s.alive, s.pid = lambda: True, lambda: 77
    s.stop()
    s.stop()                                            # it may be putting the setting back by now
    assert sent == [77] and (world.tmp / "stop").exists()


def test_the_real_modules_have_what_is_used_here():
    code = ("from netpoke import maclaunch as l, macproxy, macproc as p; from netpoke.gui import macshell as s\n"
            "l.locate, l.capture_mode, l.CHROMIUM, l.SINGLE_INSTANCE, l.other_instances, l.app_bundle, l.find_tor\n"
            "l.launch_agent, l.launch_agent_mode, l.doctor, macproxy.MacProxy.recover, macproxy.MacProxy.holder\n"
            "p.app_key, p.bundle_path, p.processes, s.current, s.Tray, s.Shell.run, s.Shell.window, s.Shell.choose\n")
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True, timeout=60)


def test_apps_around_netpoke(world):
    f = world.tmp / "connections.txt"
    f.write_text("".join(f"10:00:00  {p} (1)  1.2.3.4:443  ESTABLISHED  v4\n" for p in
                         ("safari.app", "apsd", "netpoke.app", "pid 3", "google chrome.app", "safari.app", "some tool.app")))
    assert sessions.around_netpoke(str(f)) == ["Safari", "Chrome", "some tool"]
    hints = clean(world.app.hints({"name": "All apps", "phase": "running", "failed_hosts": ["dmx.upc.ubisoft.com"],
                                   "around": ["Safari", "some tool"]}))
    assert len(hints) == 1 and hints[0]["text"].startswith("Safari was already open")     # no Ubisoft fix here


def test_elsewhere_nothing_changes(monkeypatch):
    monkeypatch.setattr(mac, "IS_MAC", False)
    for windows, _ in mac._WORDS:
        assert mac.say(windows) == windows
    assert mac.shell() is None and mac.find_tor() is None


# ---------------------------------------------------------------------------- the page

def test_page_sends_its_windows_words_through_say():
    """Every other line with such a word is part of what only a Windows state shows."""
    js = open(os.path.join(ROOT, "netpoke", "gui", "static", "app.js"), encoding="utf-8").read()
    js = re.sub(r"const MAC_WORDS = \[.*?\]\];", "", js, flags=re.S)
    js = re.sub(r"async function (?:ubisoft|storeApps)\(.*?\n}\n", "", js, flags=re.S)
    for line in js.splitlines():
        if FORBIDDEN.search(line.split("// ")[0].replace("a.exe", "")) and not re.search(
                r"say\(|^const MODE|^const waiting|\"Microsoft Store apps\"", line.strip()):
            raise AssertionError(line)


def headless():
    found = sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium_headless_shell-*/*/*headless*shell*")))
    found = [f for f in found if os.access(f, os.X_OK) and os.path.isfile(f)]
    return found[-1] if found else next((p for p in map(shutil.which, ("chromium", "google-chrome")) if p), None)


CHROMIUM = headless()                   # before a test changes $HOME


class Page:
    """A page in a headless Chromium, over its debugging pipe (no extra modules)."""

    def __init__(self, exe, url, profile, size=(480, 900)):
        read_in, self.out = os.pipe()
        self.inp, write_out = os.pipe()

        def pipes():
            # The browser reads from 3 and writes to 4; go through high numbers so neither is lost.
            os.dup2(read_in, 60)
            os.dup2(write_out, 61)
            os.dup2(60, 3)
            os.dup2(61, 4)
        self.proc = subprocess.Popen([exe, "--headless", "--no-sandbox", "--disable-gpu", "--no-proxy-server",
                                      "--password-store=basic",       # not the desktop keyring: it may hang, or ask
                                      f"--user-data-dir={profile}", f"--window-size={size[0]},{size[1]}",
                                      "--remote-debugging-pipe", "about:blank"], preexec_fn=pipes, close_fds=False,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(read_in)
        os.close(write_out)
        self.n, self.buf, self.session = 0, b"", None
        target = self.call("Target.createTarget", url="about:blank")["targetId"]
        self.session = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        self.call("Page.navigate", url=url)

    def call(self, method, **params):
        self.n += 1
        msg = {"id": self.n, "method": method, "params": params}
        if self.session:
            msg["sessionId"] = self.session
        os.write(self.out, json.dumps(msg).encode() + b"\0")
        while True:
            while b"\0" not in self.buf:
                data = os.read(self.inp, 1 << 20)
                assert data, "the browser ended"
                self.buf += data
            one, self.buf = self.buf.split(b"\0", 1)
            r = json.loads(one)
            if r.get("id") == self.n:
                assert "error" not in r, r
                return r["result"]

    def js(self, code):
        r = self.call("Runtime.evaluate", expression=code, awaitPromise=True, returnByValue=True)
        assert "exceptionDetails" not in r, r
        return r["result"].get("value")

    def wait(self, code):
        for _ in range(100):
            if self.js("!!(" + code + ")"):
                return
            time.sleep(0.1)
        raise AssertionError(code + "\n" + self.js("document.body.innerText"))

    def text(self):
        """Everything there is to read, also what only a screen reader says."""
        return clean(self.js("document.body.innerText + [...document.querySelectorAll('[aria-label],[title],[placeholder]')]"
                             ".map(e => [e.ariaLabel, e.title, e.placeholder].join(' ')).join('\\n')"))

    def shot(self, name):
        folder = os.environ.get("NETPOKE_SHOTS")
        if folder:
            with open(os.path.join(folder, name + ".png"), "wb") as fh:
                fh.write(base64.b64decode(self.call("Page.captureScreenshot")["data"]))

    def close(self):
        self.proc.kill()
        self.proc.wait()
        os.close(self.inp)
        os.close(self.out)


@pytest.mark.skipif(not CHROMIUM, reason="needs a headless Chromium")
def test_the_page_on_a_mac(world, monkeypatch):
    a = world.app
    monkeypatch.setattr(mac, "icon_png", lambda path: PNG)
    monkeypatch.setattr(checks, "connection_test", lambda cfg, sd: ([{"host": "x", "label": "Steam", "ok": True, "text": "Works."}], []))
    hold = {"id": "h", "hold": True, "phase": "running", "started": 1.0, "name": "All apps", "scope": "system", "key": "@everything",
            "app_id": "everything", "path": None, "mode": "system", "port": 5000, "counts": {"direct": 3}, "failed": 0, "log": [],
            "around": ["Safari"], "state": {"level": "connected", "label": "Connected", "detail": "Fine."}}
    running = []
    a.manager.list = lambda full=True: [dict(d) for d in running]
    httpd, _port, _token = serve(a)
    page = Page(CHROMIUM, a.url, str(world.tmp / "profile"))
    try:
        page.wait("document.querySelector('#setup button')")
        assert "the Mac's proxy setting" in page.text() and "on this Mac only" in page.text()
        page.shot("setup")
        page.js("document.querySelector('#setup button').click()")
        page.wait("document.querySelector('#setup').hidden && document.querySelector('.power h1')")
        page.text()
        page.shot("off")
        page.js("void pickApp()")
        page.wait("document.querySelectorAll('.pick button').length === 3")
        page.text()
        page.shot("pick")
        page.js("closeDialog(null)")
        running.append(hold)
        page.wait("document.querySelector('.power h1').textContent === 'Netpoke is on' && document.querySelector('#home-notes .note')")
        assert "Safari was already open" in page.text()
        page.shot("on")
        page.js("show('settings')")
        page.wait("document.querySelector('#view-settings .toggle')")
        assert "in the menu bar" in page.text() and "Fixes" not in page.text()
        page.shot("settings")
        a.do_prefs({"developer": True})
        page.wait("document.documentElement.classList.contains('dev')")
        page.text()
        page.js("show('apps')")
        page.wait("document.querySelectorAll('#apps-tiles .tile').length === 4")
        page.js("[...document.querySelectorAll('#apps-running button')].find(b => b.textContent === 'Details').click()")
        assert "Mac's proxy setting" in page.text()
        page.shot("apps")
        page.js("void tileOptions(S.apps.find(t => t.id === 'chrome'))")
        page.wait("document.querySelector('#sys')")
        assert "Use the Mac's proxy setting instead" in page.text()
        page.shot("options")
        page.js("closeDialog(null)")
        page.js("void startApp(S.apps.find(t => t.id === 'safari'))")
        page.wait("!document.querySelector('#modal').hidden")
        assert "Safari uses the Mac's proxy setting" in page.text()
        page.js("closeDialog(null)")
        # Several ended sessions: a narrow window must still show everything.
        running.extend({**hold, "id": f"e{i}", "phase": "done", "name": n} for i, n in enumerate(["Chrome", "Bash", "All apps"]))
        for view in ("logs", "diagnose"):
            page.js(f"show('{view}')")
            page.wait("document.querySelector('#view-%s').innerText.trim()" % view)
            if view == "logs":
                page.wait("document.querySelectorAll('#view-logs .choice button').length === 4")
            page.text()
            page.shot(view + "-narrow")
            assert page.js("document.documentElement.scrollWidth <= innerWidth && innerWidth < 700"), view
        page.wait("S.jobs.checks.result && document.querySelectorAll('#diag-pc li').length > 3")
        assert "This Mac" in page.text()
        page.shot("diagnose")
        httpd.shutdown()
        httpd.server_close()
        page.wait("!document.querySelector('#offline').hidden")
        assert "Applications folder" in page.text()
        page.shot("closed")
    finally:
        page.close()

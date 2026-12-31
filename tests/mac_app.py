"""CI (a real Mac): the app end to end, from the disk image. Run from the repo root:

    python3 tests/mac_app.py --dmg dist/Netpoke-<ver>.dmg --shots <folder> [--short]

Copies the app to /Applications as a user would, starts it with `open`, drives it through its
local API, and compares `networksetup` for every network service before and after: a setting of
the user's own (exceptions, a proxy that is off, an automatic proxy script) must come back
exactly, also after a kill, a "power cut", SIGTERM and an ordinary quit. Closes and reopens the
real window, takes screenshots, and checks that nothing inside the app changed.

It changes the proxy setting and /Applications of the Mac it runs on, so it only runs in CI
(or with --yes). Standard library only. The counterpart of tests/windows_installer.ps1.
"""
import argparse
import getpass
import glob
import http.server
import json
import os
import platform
import plistlib
import re
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = "/Applications/Netpoke.app"
SHELL = APP + "/Contents/MacOS/Netpoke"
BUNDLE_ID = "io.github.quadius.netpoke"
SUPPORT = os.path.expanduser("~/Library/Application Support/Netpoke")
STATE = os.path.join(SUPPORT, "state")
INSTANCE = os.path.join(STATE, "gui-instance.json")
AGENT = os.path.expanduser(f"~/Library/LaunchAgents/{BUNDLE_ID}.plist")
TMP = tempfile.mkdtemp(prefix="netpoke-e2e-")

# A tiny app of our own. As a program: a real .app that follows the Mac's proxy setting the way
# most apps do (URLSession). As a tool: counts another process's windows and asks an app to quit
# the way the Dock does, neither of which needs a permission.
PROBE_SWIFT = r"""
import AppKit
import Foundation

func fetch(_ url: String) -> String {
    let config = URLSessionConfiguration.ephemeral
    config.timeoutIntervalForRequest = 15
    let session = URLSession(configuration: config)
    let done = DispatchSemaphore(value: 0)
    var out = "no answer"
    session.dataTask(with: URL(string: url)!) { _, response, error in
        if let r = response as? HTTPURLResponse { out = "HTTP \(r.statusCode)" }
        if let e = error { out = "error: \(e.localizedDescription)" }
        done.signal()
    }.resume()
    _ = done.wait(timeout: .now() + 20)
    session.invalidateAndCancel()
    return out
}

let args = CommandLine.arguments
switch args.count > 1 ? args[1] : "loop" {
case "once":
    print(fetch(args[2]))
case "windows":
    let pid = Int(args[2])!
    let all = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] ?? []
    print(all.filter { ($0[kCGWindowOwnerPID as String] as? Int) == pid
                       && ($0[kCGWindowLayer as String] as? Int) == 0 }.count)
case "quit":
    let apps = NSRunningApplication.runningApplications(withBundleIdentifier: args[2])
    print(apps.map { $0.terminate() })
default:
    for _ in 0..<600 { print(fetch("https://example.com/")); fflush(stdout); sleep(2) }
}
"""


class Failure(Exception):
    pass


def fail(msg):
    raise Failure(msg)


def step(msg):
    print(f"\n=== {msg}", flush=True)


def say(msg):
    print(f"  {msg}", flush=True)


def soft(msg):
    """Worth seeing in the run's summary, but this machine may be the reason."""
    print(f"::warning title=mac_app.py::{msg}", flush=True)


def run(*cmd, check=True, timeout=120):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
    if check and p.returncode != 0:
        fail(f"{' '.join(cmd)} exited with {p.returncode}: {p.stdout.strip()[-1500:]}")
    return p.stdout


def wait_for(what, cond, seconds=60, every=0.5):
    end = time.monotonic() + seconds
    while True:
        value = cond()
        if value:
            return value
        if time.monotonic() > end:
            fail(f"timed out after {seconds} s waiting for: {what}")
        time.sleep(every)


# ---------------------------------------------------------------- what macOS says about the proxy

GETTERS = ("-getwebproxy", "-getsecurewebproxy", "-getsocksfirewallproxy", "-getautoproxyurl",
           "-getproxyautodiscovery", "-getproxybypassdomains")


def services():
    """(all, enabled) network services. The first line explains that * marks a disabled one."""
    lines = run("/usr/sbin/networksetup", "-listallnetworkservices").splitlines()[1:]
    lines = [x for x in lines if x.strip()]
    return [x.lstrip("*") for x in lines], [x for x in lines if not x.startswith("*")]


def nets(getter, service):
    return run("/usr/sbin/networksetup", getter, service).strip()


def snapshot():
    return {(s, g): nets(g, s) for s in services()[0] for g in GETTERS}


def differences(before, after):
    return [f"{s} {g}: {before.get((s, g))!r} -> {after.get((s, g))!r}"
            for s, g in sorted(set(before) | set(after)) if before.get((s, g)) != after.get((s, g))]


def expect_restored(base, why, seconds=20):
    t = time.monotonic()
    try:
        wait_for(why, lambda: not differences(base, snapshot()), seconds)
    except Failure:
        fail(f"{why}: the Mac's proxy setting is not what it was:\n    "
             + "\n    ".join(differences(base, snapshot())))
    left = [line for line in scutil().splitlines() if "127.0.0.1" in line and "ProxyAutoConfigURLString" not in line]
    if left:
        fail(f"{why}: still in scutil --proxy: {left}")
    say(f"{why}: every network service is exactly as before ({time.monotonic() - t:.1f} s)")


def scutil():
    return run("/usr/sbin/scutil", "--proxy")


def bypass(service):
    return nets("-getproxybypassdomains", service).splitlines()


def points_at_us(port):
    """None if every enabled service sends web traffic to our port, else what is wrong."""
    for s in services()[1]:
        for g in ("-getwebproxy", "-getsecurewebproxy"):
            text = nets(g, s)
            if not {"Enabled: Yes", "Server: 127.0.0.1", f"Port: {port}"} <= set(text.splitlines()):
                return f"{s} {g}: {text!r}"
        if "Enabled: Yes" in nets("-getautoproxyurl", s).splitlines():
            return f"{s}: the automatic proxy script is still on and would win"
    now = scutil()
    for line in ("HTTPEnable : 1", "HTTPProxy : 127.0.0.1", f"HTTPPort : {port}",
                 "HTTPSEnable : 1", "HTTPSProxy : 127.0.0.1", f"HTTPSPort : {port}"):
        if line not in now:
            return f"scutil --proxy has no '{line}':\n{now}"
    return None


class Pac(http.server.BaseHTTPRequestHandler):
    """The user's own automatic proxy script (it says: connect directly)."""

    def do_GET(self):
        body = b'function FindProxyForURL(url, host) { return "DIRECT"; }'
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ns-proxy-autoconfig")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class PacServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        """Without the look-up of this Mac's name, for which macOS would ask permission."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def users_own_settings(service):
    """Give the Mac the kind of setting that is easy to lose. Returns a function that undoes it."""
    old_bypass = [x for x in bypass(service) if " " not in x]       # "There aren't any..." is a sentence
    pac = PacServer(("127.0.0.1", 0), Pac)
    threading.Thread(target=pac.serve_forever, daemon=True).start()
    ns = "/usr/sbin/networksetup"
    run(ns, "-setproxybypassdomains", service, "intranet.example", "*.local", "169.254/16")
    run(ns, "-setwebproxy", service, "old-proxy.example", "3128")
    run(ns, "-setwebproxystate", service, "off")
    run(ns, "-setautoproxyurl", service, f"http://127.0.0.1:{pac.server_address[1]}/own.pac")
    run(ns, "-setautoproxystate", service, "on")

    def undo():
        for s in services()[1]:
            for what in ("-setwebproxystate", "-setsecurewebproxystate", "-setautoproxystate"):
                run(ns, what, s, "off", check=False)
        run(ns, "-setproxybypassdomains", service, *(old_bypass or ["Empty"]), check=False)
    return undo


# ---------------------------------------------------------------- the running app

class Running:
    base = token = None
    pid = 0


def instance():
    try:
        with open(INSTANCE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def api(path, body=None, token=True, timeout=30):
    req = urllib.request.Request(f"{Running.base}/api/{path}",
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    if token:
        req.add_header("X-Netpoke-Token", Running.token)
    # Never through a proxy: the Mac's setting may point at Netpoke itself.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
        return json.load(r)


def attach(seconds=60):
    """Wait for the app to be up, and talk to it."""
    def up():
        inst = instance()
        if not inst:
            return False
        Running.base, Running.token = f"http://127.0.0.1:{inst['port']}", inst["token"]
        Running.pid = inst["pid"]
        try:
            return api("ping")["ok"]
        except (OSError, ValueError):
            return False
    wait_for("the app to start", up, seconds)


def open_app(*args):
    run("/usr/bin/open", APP, *(["--args", *args] if args else []))


def processes(root=APP):
    """[(pid, command)] of everything that runs from the app."""
    out = []
    for line in run("/bin/ps", "-axww", "-o", "pid=,stat=,command=").splitlines():
        pid, stat, command = line.split(None, 2)
        if root + "/" in command and not stat.startswith("Z") and int(pid) != os.getpid():
            out.append((int(pid), command))
    return out


def shell_pid():
    return next((pid for pid, cmd in processes() if cmd.split(" --")[0] == SHELL), 0)


def expect_gone(why):
    try:
        wait_for(why, lambda: not processes(), 60)
    except Failure:
        fail(f"{why}: still running: {processes()}")
    if os.path.exists(INSTANCE):
        fail(f"{why}: the instance file was left")
    say(f"{why}: no process left")


def job(name, start, seconds=90):
    api(name, start)

    def finished():
        j = api("state")["jobs"][name]
        if j["error"]:
            fail(f"{name}: {j['error']}")
        return not j["running"] and j["result"]
    return wait_for(name, finished, seconds)


def session(sid):
    return next((s for s in api("state")["sessions"] if s["id"] == sid), {})


def connected(sid, seconds=60):
    def check():
        s = session(sid)
        if s.get("phase") == "done":
            fail(f"the session ended: {s['state']}")
        return s if s.get("state", {}).get("level") in ("connected", "alternative") else None
    return wait_for("a real connection through the session", check, seconds)


def ended(sid, seconds=90):
    return wait_for("the session to end", lambda: (lambda s: s if s.get("phase") == "done" else None)(session(sid)),
                    seconds)


def power(on):
    if on is not None:
        r = api("power", {"on": on})
        if r.get("error"):
            fail(f"power {'on' if on else 'off'}: {r['error']}")

    def check():
        p = api("state")["power"]
        if p.get("error"):
            fail(f"the switch: {p['text']}")
        return p if p["state"] == ("off" if on is False else "on") else None
    p = wait_for(f"the switch to be {'off' if on is False else 'on'}", check, 90)
    if on is False:
        return p
    s = held()
    wrong = points_at_us(s["port"])
    if wrong:
        fail(f"on, but the setting isn't: {wrong}")
    return s


def held():
    """The session behind the switch."""
    return next((s for s in reversed(api("state")["sessions"]) if s["hold"] and s["phase"] != "done"), None) \
        or fail("no session behind the switch")


def proxy_log(folder):
    try:
        with open(os.path.join(folder, "proxy.log"), encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def logged(s, pattern, seconds=40):
    m = wait_for(f"'{pattern}' in the session's log", lambda: re.search(f".*(?:{pattern}).*", proxy_log(s["folder"])),
                 seconds)
    return m.group(0).strip()


# ---------------------------------------------------------------- windows and screenshots

SHOTS = ""


def screenshot(name):
    """Best effort: never the reason a run fails."""
    try:
        subprocess.run(["/usr/sbin/screencapture", "-x", os.path.join(SHOTS, name + ".png")],
                       timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        say(f"(no screenshot {name}: {type(e).__name__})")


def build_probe():
    contents = os.path.join(TMP, "Probe.app", "Contents")
    os.makedirs(contents + "/MacOS")
    with open(contents + "/Info.plist", "wb") as fh:
        plistlib.dump({"CFBundleIdentifier": "example.netpoke.probe", "CFBundleName": "Probe",
                       "CFBundleExecutable": "Probe", "CFBundlePackageType": "APPL",
                       "LSUIElement": True}, fh)
    source = os.path.join(TMP, "probe.swift")
    with open(source, "w", encoding="utf-8") as fh:
        fh.write(PROBE_SWIFT)
    run("/usr/bin/xcrun", "swiftc", "-suppress-warnings", source, "-o", contents + "/MacOS/Probe", timeout=300)
    return contents + "/MacOS/Probe"


def windows(probe):
    pid = shell_pid()
    return int(run(probe, "windows", str(pid)).strip()) if pid else 0


def close_window(probe):
    """Click the red button, as a person would. False if this machine does not allow it."""
    script = ('tell application "System Events" to tell (first process whose unix id is %d) to click '
              '(first button of window 1 whose subrole is "AXCloseButton")' % shell_pid())
    out = run("/usr/bin/osascript", "-e", script, check=False, timeout=60)
    try:
        # Not through the API: asking for the state counts as a page that is still there.
        wait_for("the window to close", lambda: windows(probe) == 0, 20)
        return True
    except Failure:
        if re.search(r"not allowed|-1743|-25211|-1719", out):
            return False
        fail(f"the window did not close: {out.strip()}")


# ---------------------------------------------------------------- the bundle

def fingerprint():
    out = {}
    for root, dirs, files in os.walk(APP):
        for name in files + dirs:
            p = os.path.join(root, name)
            st = os.lstat(p)
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def verify_signature():
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", "--verbose=2", APP)


def install(dmg, version, short):
    step("Install: open the disk image, copy the app to Applications")
    mount = os.path.join(TMP, "dmg")
    os.makedirs(mount)
    run("/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", mount, dmg)
    try:
        say("on the disk image: " + ", ".join(sorted(os.listdir(mount))))
        if not os.path.islink(os.path.join(mount, "Applications")):
            fail("the disk image has no Applications shortcut to drag to")
        if not short:
            inside = os.path.join(mount, "Netpoke.app")
            run("/usr/bin/open", inside)
            time.sleep(5)
            screenshot("0-from-the-disk-image")
            if instance():
                fail("started from the disk image, the app should only ask to be moved")
            wait_for("the copy on the disk image to be gone", lambda: not [
                os.kill(pid, signal.SIGKILL) for pid, _ in processes(inside)], 10)
        shutil.rmtree(APP, ignore_errors=True)
        run("/usr/bin/ditto", os.path.join(mount, "Netpoke.app"), APP)
    finally:
        for _ in range(5):
            if subprocess.run(["/usr/bin/hdiutil", "detach", mount], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(2)
    verify_signature()
    with open(APP + "/Contents/Info.plist", "rb") as fh:
        info = plistlib.load(fh)
    archs = run("/usr/bin/lipo", "-archs", SHELL).split()
    say(f"{info['CFBundleIdentifier']} {info['CFBundleShortVersionString']} for {', '.join(archs)}; signature is valid")
    if info["CFBundleIdentifier"] != BUNDLE_ID or info["CFBundleShortVersionString"] != version:
        fail(f"Info.plist: {info['CFBundleIdentifier']} {info['CFBundleShortVersionString']}, expected {version}")
    if set(archs) != {"arm64", "x86_64"}:
        fail(f"not a universal app: {archs}")


# ---------------------------------------------------------------- the steps

def check_state(version):
    step("App: state, checks, connection test")
    st = api("state")
    say(f"version {st['version']}, platform {st['platform']}; apps: {', '.join(a['id'] for a in st['apps'])}")
    if st["version"] != version or st["platform"] != "mac" or not st["all_apps"]["available"]:
        fail(f"unexpected state: {st['version']} {st['platform']} {st['all_apps']}")
    try:
        api("state", token=False)
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
    else:
        fail("the API answered without the token")
    python = next(cmd for pid, cmd in processes() if pid == Running.pid)
    if f"python-{platform.machine()}/" not in python:
        fail(f"not the Python for this processor ({platform.machine()}): {python}")
    checks = job("checks", {})
    for c in checks:
        say(f"[{c['state']}] {c['title']}: {c['text']}")
        if re.search(r"\bWindows\b|\bPC\b", c["title"] + " " + c["text"]):
            fail("a text about Windows on a Mac")
    if any(c["state"] == "error" for c in checks):
        fail("a check failed on a clean install")
    sites = job("test", {})["sites"]
    for s in sites:
        say(f"{s['label']}: ok={s['ok']} method={s['method']} {s['text']}")
    if not any(s["host"] == "example.com" and s["ok"] for s in sites):
        fail("connection test: example.com")


def check_command_line():
    step("The netpoke command inside the app")
    out = run(APP + "/Contents/Resources/netpoke", "doctor")
    print(out)
    if re.search(r"\bWindows\b", out):
        fail("a text about Windows on a Mac")


def check_one_app(base):
    step("App: one program through Netpoke; the Mac's proxy setting is not touched; Stop closes it")
    script = os.path.join(TMP, "netapp.sh")
    with open(script, "w") as fh:
        fh.write("while :; do /usr/bin/curl -s -o /dev/null -m 10 https://example.com/; sleep 2; done\n")
    r = api("start", {"path": "/bin/bash", "args": f'"{script}"'})
    if "session" not in r:
        fail(f"start: {r}")
    s = connected(r["session"])
    say(f"{s['name']}: {s['state']['label']} - {s['state']['detail']} (mode {s['mode']})")
    if s["scope"] != "app" or differences(base, snapshot()):
        fail(f"an app-only session changed the setting (scope {s['scope']}): {differences(base, snapshot())}")
    api("stop", {"id": s["id"]})
    s = ended(s["id"])
    say(f"after Stop: {s['state']['label']} - {s['state']['detail']}")
    if s["state"]["level"] != "stopped" or script in run("/bin/ps", "-axww", "-o", "command="):
        fail("the program was left running")


def check_chrome(base):
    step("App: Chrome, only this app")
    if not any(a["id"] == "chrome" for a in api("state")["apps"]):
        return soft("Chrome isn't installed here: not tested")
    if os.environ.get("GITHUB_ACTIONS"):
        # Never opened on this throw-away Mac: macOS would wait for someone to click "Open".
        run("/usr/bin/sudo", "-n", "/usr/bin/xattr", "-dr", "com.apple.quarantine",
            next(a["path"] for a in api("state")["apps"] if a["id"] == "chrome"), check=False)
    r = api("start", {"app_id": "chrome", "args": "--no-first-run --no-default-browser-check "
                                                  "--use-mock-keychain https://example.com/"})
    if "session" not in r:
        fail(f"start Chrome: {r}")
    s = connected(r["session"], 90)
    say(f"Chrome: {s['state']['label']}, mode {s['mode']}, {s['counts']}")
    if s["scope"] != "app" or differences(base, snapshot()):
        fail("Chrome should not need the Mac's proxy setting")
    api("stop", {"id": s["id"]})
    s = ended(s["id"], 110)
    if s["state"]["level"] != "stopped":
        fail(f"Chrome stop: {s['state']}")


def check_switch(probe, service, base, short):
    step("App: the switch asks first, sets every network service, and restores it exactly")
    if not api("start", {"app_id": "everything"}).get("need_consent"):
        fail("no consent asked before changing the Mac's proxy setting")
    if differences(base, snapshot()):
        fail("the setting changed before consent")
    api("prefs", {"developer": True})
    api("exclude-site", {"site": "https://Portal.Example.net/login"})
    s = power(True)
    say(f"on, port {s['port']}: {', '.join(services()[1])}")
    for entry in ("intranet.example", "portal.example.net", "*.portal.example.net"):
        if entry not in bypass(service):
            fail(f"{entry} missing from the exceptions: {bypass(service)}")
    out = run(probe, "once", "https://example.com/").strip()
    say(f"an app that follows the Mac's proxy setting: {out}; {logged(s, 'example.com:443 -> ')}")
    if not out.startswith("HTTP 2"):
        fail("the request through Netpoke failed")
    if api("start", {"app_id": "everything", "consent": True}).get("session"):
        fail("a second session with the Mac's proxy setting was allowed")
    check_agent("--restore")

    say("a site excluded while on")
    api("exclude-site", {"site": "late.example.net"})
    wait_for("the site in the exceptions", lambda: "late.example.net" in bypass(service), 15)
    wait_for("the site in scutil --proxy", lambda: "late.example.net" in scutil(), 5)
    if "intranet.example" not in bypass(service):
        fail("the user's own exception was lost on the way")

    say("a program excluded while on")
    client = subprocess.Popen([probe], stdout=subprocess.DEVNULL)
    try:
        r = api("exclude-app", {"path": probe.split("/Contents/")[0]})
        if r.get("exe") != "probe.app":
            fail(f"exclude-app: {r}")
        say(logged(s, "example.com:443 -> .*excluded app"))
    finally:
        client.kill()
        client.wait()
    if not any(a["exe"] == "probe.app" for a in api("state")["exclude"]["apps"]):
        fail("the excluded app isn't listed")
    if not short:
        say("open programs offered: " + ", ".join(p["name"] for p in api("programs", {})["programs"]))
        check_safari(probe, s)
    api("unexclude", {"exe": "probe.app"})
    api("unexclude", {"site": "late.example.net"})
    wait_for("the site to leave the exceptions", lambda: "late.example.net" not in bypass(service), 15)
    api("unexclude", {"site": "portal.example.net"})
    power(False)
    expect_restored(base, "switched off")


def check_safari(probe, s):
    """Safari's connections come from a helper of the system, not from Safari itself."""
    try:
        run("/usr/bin/open", "-a", "Safari", "https://example.org/", timeout=60)
        say(logged(s, "example.org:443 -> ", 45))
        api("exclude-app", {"path": "/Applications/Safari.app"})
        time.sleep(2)
        run("/usr/bin/open", "-a", "Safari", "https://www.example.net/", timeout=60)
        say(logged(s, "example.net:443 -> .*excluded app", 45))
    except (Failure, subprocess.SubprocessError) as e:
        soft(f"Safari: {e}")
        screenshot("safari-problem")
    finally:
        api("unexclude", {"exe": "safari.app"})
        run(probe, "quit", "com.apple.Safari", check=False)


def check_other_program(service, base):
    step("App: a setting another program changed meanwhile is left alone")
    ns = "/usr/sbin/networksetup"
    power(True)
    run(ns, "-setwebproxy", service, "other-program.example", "8080")
    power(False)
    now = nets("-getwebproxy", service)
    if "Server: other-program.example" not in now or "Enabled: Yes" not in now.splitlines():
        fail(f"the other program's setting was overwritten: {now!r}")
    secure = nets("-getsecurewebproxy", service)
    if "Server: 127.0.0.1" in secure and "Enabled: Yes" in secure.splitlines():
        fail("the rest still points at Netpoke, which is off")
    # Back to the user's own setting, by hand, for the steps that follow.
    port = re.search(r"Port: (\d+)", base[service, "-getwebproxy"]).group(1)
    run(ns, "-setwebproxy", service, "old-proxy.example", port)
    run(ns, "-setwebproxystate", service, "off")
    pac = re.search(r"URL: (\S+)", base[service, "-getautoproxyurl"]).group(1)
    run(ns, "-setautoproxyurl", service, pac)
    run(ns, "-setautoproxystate", service, "on")
    run(ns, "-setproxybypassdomains", service, *base[service, "-getproxybypassdomains"].splitlines())
    if differences(base, snapshot()):
        say("left different by this step (not a fault): " + "; ".join(differences(base, snapshot())))


def check_diagnose():
    step("App: diagnose a site")
    api("diagnose", {"site": "example.com"})

    def finished():
        j = api("state")["jobs"]["diagnose"]
        return not j["running"] and j["result"].get("verdict") and j["result"]
    d = wait_for("the diagnosis", finished, 60)
    for s in d["steps"]:
        say(f"[{s['state']}] {s['title']}: {s['text']}")
    say(f"{d['verdict']}: {d['headline']}")
    if d["verdict"] != "open":
        fail(f"example.com is open here, got {d['verdict']}")


def check_report():
    step("App: report")
    api("report", {})
    try:
        rep = wait_for("the report", lambda: api("state")["jobs"]["report"]["result"], 60)
    except Failure:
        # macOS may ask whether Netpoke may use the Downloads folder, and nobody is here to answer.
        screenshot("report-problem")
        return soft("the report was not written within 60 s (see the report-problem screenshot)")
    with zipfile.ZipFile(rep["path"]) as z:
        names = z.namelist()
        text = b"\n".join(z.read(n) for n in names)
    say(f"{len(names)} files in {rep['path']}")
    if os.path.expanduser("~").encode() in text or f"/{getpass.getuser()}/".encode() in text:
        fail("the user's folder is in the report")
    if b"PRIVATE KEY" in text:
        fail("a private key in the report")


def check_killed(base):
    step("Killed outright (kill -9): the watchdog puts the setting back")
    s = power(True)
    os.kill(s["pid"], signal.SIGKILL)
    expect_restored(base, "after kill -9", 20)
    s = ended(s["id"], 20)
    say(f"the app shows: {s['state']['label']} - {s['state']['detail']}")
    if api("state")["leftover_proxy"]:
        fail("the app still reports a leftover setting")


def check_agent(flag):
    with open(AGENT, "rb") as fh:
        plist = plistlib.load(fh)
    args = plist["ProgramArguments"]
    if args[0] != SHELL or not os.access(args[0], os.X_OK) or flag not in args or plist["Label"] != BUNDLE_ID:
        fail(f"launch agent, expected {flag}: {plist}")
    if not plist.get("RunAtLoad"):
        fail("the launch agent does not run at sign-in")
    say(f"at sign-in: {' '.join(args)}")


def check_power_cut(base):
    step("Everything killed at once (a power cut): the sign-in entry puts the setting back")
    s = power(True)
    for _ in range(3):                      # the watchdog too, before it can act
        for pid, _cmd in processes():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    wait_for("everything to be dead", lambda: not processes(), 10)
    if points_at_us(s["port"]):
        return soft("the setting was already back before the sign-in entry ran: not tested")
    check_agent("--restore")
    run(*plist_command(), timeout=60)
    expect_restored(base, "after the sign-in entry ran", 5)


def plist_command():
    with open(AGENT, "rb") as fh:
        return plistlib.load(fh)["ProgramArguments"]


def check_window(probe, base):
    step("Window: closing it leaves Netpoke on; opening the app again shows it again")
    api("prefs", {"developer": False})
    wait_for("the window", lambda: windows(probe) == 1, 20)
    time.sleep(3)
    screenshot("1-first-run")
    api("prefs", {"first_run_done": True})
    time.sleep(2)
    screenshot("2-off")
    api("exclude-site", {"site": "library.example.edu"})
    s = power(True)
    time.sleep(3)
    screenshot("3-on")
    api("prefs", {"theme": "dark"})
    time.sleep(2)
    screenshot("4-on-dark")
    api("prefs", {"theme": "system"})
    if close_window(probe):
        time.sleep(6)
        screenshot("5-closed-still-on")
        if not processes() or api("state")["power"]["state"] != "on" or points_at_us(s["port"]):
            fail("closing the window turned Netpoke off")
        shell, python = shell_pid(), Running.pid
        open_app()
        wait_for("the window again", lambda: windows(probe) == 1, 20)
        attach()
        if (shell_pid(), Running.pid) != (shell, python):
            fail("opening the app again started a second copy")
        say("closed, still on, and shown again by the same app")
    else:
        soft("this machine does not let the test click: closing the window was not tested")
    api("unexclude", {"site": "library.example.edu"})
    power(False)
    expect_restored(base, "switched off")


def check_screens():
    step("Window: Settings and developer mode as the user sees them")
    api("prefs", {"developer": True})
    for name, view in (("6-settings", "settings"), ("7-dev-apps", "apps"), ("8-dev-logs", "logs"),
                       ("9-dev-diagnose", "diagnose")):
        api("navigate", {"view": view})
        time.sleep(3)
        screenshot(name)
    api("navigate", {"view": "home"})
    api("prefs", {"developer": False})


def check_quit(probe, base):
    step("Quit from the app while it is on: everything is put back, nothing keeps running")
    power(True)
    api("quit", {"stop_sessions": True})
    expect_gone("after Quit")
    expect_restored(base, "after Quit", 1)


def check_background(probe, base):
    step("Started at sign-in (--background): on, no window; SIGTERM puts everything back")
    open_app("--background")
    attach()
    power(None)
    time.sleep(2)
    screenshot("10-background")
    if windows(probe):
        fail("a window opened at sign-in")
    api("signin", {"on": True})
    check_agent("--background")
    if not api("state")["signin"]:
        fail("the app does not show that it starts at sign-in")
    api("signin", {"on": False})
    if os.path.exists(AGENT) and "--background" in plist_command():
        fail("still starts at sign-in after switching that off")
    os.kill(shell_pid(), signal.SIGTERM)
    expect_gone("after SIGTERM")
    expect_restored(base, "after SIGTERM", 1)


def check_system_quit(probe, base):
    step("Quit by macOS (Dock, or signing out) while it is on")
    open_app()
    attach()
    wait_for("the window", lambda: windows(probe) == 1, 20)
    power(True)
    run(probe, "quit", BUNDLE_ID)
    expect_gone("after macOS asked it to quit")
    expect_restored(base, "after macOS asked it to quit", 1)


def explain_failure():
    """What is needed to understand a failed run, in the log and with the screenshots."""
    screenshot("failure")
    print("\n--- processes")
    for pid, cmd in processes():
        print(pid, cmd)
    print("--- proxy setting\n" + scutil())
    try:
        st = api("state", timeout=5)
        print("--- state\n" + json.dumps({k: st[k] for k in ("power", "sessions", "activity", "leftover_proxy")},
                                         indent=1)[-6000:])
    except Exception as e:      # noqa: BLE001 - the app may be the thing that is broken
        print(f"--- the app does not answer: {e}")
    shell_log = os.path.expanduser("~/Library/Logs/Netpoke/app.log")
    for pattern in (shell_log, "*.log", "sessions/*/output.txt", "runs/*/proxy.log"):
        for path in sorted(glob.glob(os.path.join(STATE, pattern)), key=os.path.getmtime)[-3:]:
            with open(path, encoding="utf-8", errors="replace") as fh:
                print(f"--- {path}\n{fh.read()[-3000:]}")
    print(run("/usr/bin/log", "show", "--last", "3m", "--style", "compact", "--predicate",
              'process == "Netpoke"', check=False)[-3000:])
    reports = os.path.expanduser("~/Library/Logs/DiagnosticReports")
    for path in glob.glob(os.path.join(reports, "Netpoke*")) + glob.glob(os.path.join(reports, "python3*")):
        shutil.copy(path, SHOTS)


def main():
    global SHOTS
    ap = argparse.ArgumentParser()
    ap.add_argument("--dmg", required=True)
    ap.add_argument("--shots", default=os.path.join(TMP, "shots"))
    ap.add_argument("--short", action="store_true", help="the essentials only (the second processor type)")
    ap.add_argument("--yes", action="store_true", help="run outside CI, changing this Mac")
    a = ap.parse_args()
    if sys.platform != "darwin":
        sys.exit("this test needs a Mac")
    if not (a.yes or os.environ.get("CI")):
        sys.exit("this test changes the proxy setting and /Applications of this Mac; add --yes to run it anyway")
    SHOTS = os.path.abspath(a.shots)
    os.makedirs(SHOTS, exist_ok=True)
    with open(os.path.join(REPO, "pyproject.toml"), encoding="utf-8") as fh:
        version = re.search(r'^version = "(.*)"', fh.read(), re.M).group(1)
    print(f"macOS {platform.mac_ver()[0]} on {platform.machine()}, Netpoke {version}")
    undo = None
    try:
        probe = build_probe()
        install(a.dmg, version, a.short)
        before = fingerprint()
        service = services()[1][0]
        undo = users_own_settings(service)
        base = snapshot()
        say(f"network services: {', '.join(services()[0])}; the user's own settings are on {service}")

        step("Start the app as the Finder does")
        open_app()
        attach()
        check_state(version)
        check_command_line()
        check_switch(probe, service, base, a.short)
        check_killed(base)
        if not a.short:
            check_one_app(base)
            check_chrome(base)
            check_diagnose()
            check_report()
            check_window(probe, base)
            check_screens()
        check_quit(probe, base)
        check_background(probe, base)
        if not a.short:
            check_system_quit(probe, base)
            open_app()
            attach()
            check_power_cut(base)
            # Last, because it leaves a setting that this test, not the app, has to put back.
            open_app()
            attach()
            check_other_program(service, base)
            api("quit", {"stop_sessions": True})
            expect_gone("after the last Quit")

        step("Nothing inside the app changed")
        verify_signature()
        after = fingerprint()
        changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
        if changed:
            fail(f"written inside the app: {changed[:10]}")
        print("\nALL MAC CHECKS PASSED")
        return 0
    except Exception as e:      # noqa: BLE001 - explained, then the run fails
        print(f"\n::error title=mac_app.py::{type(e).__name__}: {e}", flush=True)
        if not isinstance(e, Failure):
            import traceback
            traceback.print_exc()
        try:
            explain_failure()
        except Exception as e2:  # noqa: BLE001
            print(f"(could not collect everything: {type(e2).__name__}: {e2})")
        return 1
    finally:
        for pid, _cmd in processes():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if undo:
            undo()
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

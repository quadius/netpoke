"""Mac launcher: the same per-site chain as on Windows and Linux, reached through a local proxy.

macOS has no per-program network namespace, and capturing traffic would need an extension approved by
Apple. So traffic is brought to the proxy in one of three ways, chosen per program (as winlaunch does):

  env      HTTP(S)_PROXY / ALL_PROXY for the program only (command-line programs)
  flag     --proxy-server for Chromium-family browsers (Chrome, Edge, Brave, Vivaldi, Opera)
  system   the Mac's proxy setting (macproxy), set while the app runs and restored afterwards:
           every other app. Safari, Steam, Roblox and nearly all Mac apps follow it.

Apps are opened as the Finder does (`open`), not as child processes: macOS would otherwise treat what
they do, such as asking for the microphone, as done by netpoke.
"""
import contextlib
import copy
import ctypes
import glob
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from . import macproc, winlaunch
from . import proxy as proxymod
from .exclusions import Exclusions
from .macproc import app_key
from .macproxy import MacProxy
from .policy import DEFAULTS, load_config

IS_MAC = sys.platform == "darwin"
OPEN = "/usr/bin/open"
AGENT_LABEL = "io.github.quadius.netpoke"
APP_DIRS = ["/Applications", "~/Applications", "/System/Applications", "/Applications/Utilities"]
# An app started from the Finder does not have these on its PATH.
TOOL_DIRS = ["/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"]

CHROMIUM = {"google chrome.app", "google chrome beta.app", "google chrome dev.app", "google chrome canary.app",
            "microsoft edge.app", "microsoft edge beta.app", "microsoft edge dev.app", "microsoft edge canary.app",
            "brave browser.app", "brave browser beta.app", "brave browser nightly.app", "vivaldi.app", "opera.app",
            "opera gx.app", "chromium.app", "helium.app", "thorium.app", "yandex.app"}
SINGLE_INSTANCE = {"steam.app": "Steam", "roblox.app": "Roblox", "firefox.app": "Firefox", "zen.app": "Zen",
                   "librewolf.app": "LibreWolf", **{c: c[:-4].title() for c in CHROMIUM},
                   "google chrome.app": "Chrome", "microsoft edge.app": "Edge", "brave browser.app": "Brave",
                   "opera gx.app": "Opera GX"}
KNOWN = {"steam": "Steam.app", "roblox": "Roblox.app", "safari": "Safari.app", "chrome": "Google Chrome.app",
         "msedge": "Microsoft Edge.app", "edge": "Microsoft Edge.app", "brave": "Brave Browser.app",
         "ungoogled-chromium": "Chromium.app"}


# ---------------------------------------------------------------------------- paths and apps

def _support():
    return os.path.expanduser("~/Library/Application Support/Netpoke")


def state_dir():
    return os.environ.get("NETPOKE_STATE") or os.path.join(_support(), "state")


def config_path():
    return os.environ.get("NETPOKE_CONFIG") or os.path.join(_support(), "config.json")


def _find_app(name):
    """Path of an app by its name ('discord', 'Discord.app') in the usual folders, or None."""
    want = name.lower().removesuffix(".app") + ".app"
    for folder in map(os.path.expanduser, APP_DIRS):
        try:
            hit = next((f for f in sorted(os.listdir(folder)) if f.lower() == want), None)
        except OSError:
            continue
        if hit:
            return os.path.join(folder, hit)
    # Safari may live on a volume of its own that /Applications only shows.
    return next(iter(glob.glob("/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app")),
                None) if want == "safari.app" else None


def find_steam():
    return _find_app("Steam")


def find_roblox():
    return _find_app("Roblox")


def default_apps():
    return {
        "roblox": {"description": "Roblox", "cmd": ["@roblox"], "tor": False, "rules": []},
        "steam": {"description": "Steam client", "cmd": ["@steam"], "tor": False, "rules": []},
    }


def _which(name):
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(TOOL_DIRS))


def locate(name):
    """Path of an app bundle or a program, by path or by name; None if it is not there."""
    path = os.path.expanduser(name).rstrip("/") or name
    if os.path.isfile(path) or (path.lower().endswith(".app") and os.path.isdir(path)):
        return path
    if "/" in name:
        return None
    key = name.lower().removeprefix("@")
    if key in KNOWN:
        return _find_app(KNOWN[key])
    return _which(name) or _find_app(name)


def resolve_cmd(cmd):
    """Expand @steam / @roblox and bare names to the installed app or program."""
    cmd = list(cmd)
    if not cmd:
        return cmd
    found = locate(cmd[0])
    if not found and cmd[0].startswith("@"):
        sys.exit(f"netpoke: {cmd[0][1:].capitalize()} is not installed where netpoke looks for it.\n"
                 "         Run it by path instead: netpoke \"/path/to/Program.app\"")
    if not found:
        sys.exit(f"netpoke: could not start {cmd[0]}: there is no such app or program on this Mac")
    return [found, *cmd[1:]]


def _executable(bundle):
    try:
        with open(os.path.join(bundle, "Contents", "Info.plist"), "rb") as fh:
            return plistlib.load(fh).get("CFBundleExecutable") or None
    except Exception:                   # noqa: BLE001 - another program's file: any damage is possible
        return None


def program_of(path):
    """The executable inside an app bundle, or the path itself."""
    path = path.rstrip("/")
    if not path.lower().endswith(".app"):
        return path
    return os.path.join(path, "Contents", "MacOS", _executable(path) or os.path.basename(path)[:-4])


def app_of(path):
    """The app a path stands for: a bundle, or its main program. None for a command-line program,
    also for one that an app brings along."""
    path = path.rstrip("/")
    if path.lower().endswith(".app"):
        return path
    m = re.fullmatch(r"(.+\.app)/Contents/MacOS/([^/]+)", path, re.I)
    return m.group(1) if m and _executable(m.group(1)) in (None, m.group(2)) else None


def is_command(cmd):
    """A command-line program: its own exit code says enough."""
    path = locate(cmd[0]) if cmd else None
    return bool(path) and not app_of(path)


def capture_mode(path, force_system=False):
    if force_system:
        return "system"
    bundle = app_of(path)
    if not bundle:
        return "env"
    return "flag" if app_key(bundle) in CHROMIUM else "system"


# ---------------------------------------------------------------------------- processes

def _is_main(path):
    """Is this an app's main program, not one of its helpers (which may outlive it)?"""
    bundle = macproc.bundle_path(path)
    if not bundle:
        return True
    m = re.fullmatch(r"/Contents/MacOS/([^/]+)|/Wrapper/[^/]+\.app/[^/]+", path[len(bundle):])   # or an iPad app
    return bool(m) and (not m.group(1) or _executable(bundle) in (None, m.group(1)))


def other_instances(key, procs=None):
    """PIDs of an app that is open, by its app_key."""
    return [pid for pid, path in (macproc.processes() if procs is None else procs)
            if pid != os.getpid() and app_key(path) == key and _is_main(path)]


def quit_app(pid):
    """Ask an app to quit, as its own Quit menu does (it may ask to save first). False if the
    process is not an app that can be asked."""
    if not IS_MAC:
        return False
    try:
        objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc.objc_getClass.restype = objc.sel_registerName.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [ctypes.c_char_p]
        ptr = ctypes.c_void_p
        send = ctypes.cast(objc.objc_msgSend, ptr).value
        find = ctypes.CFUNCTYPE(ptr, ptr, ptr, ctypes.c_int)(send)
        ask = ctypes.CFUNCTYPE(ctypes.c_bool, ptr, ptr)(send)
        app = find(objc.objc_getClass(b"NSRunningApplication"),
                   objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"), pid)
        return bool(app) and ask(app, objc.sel_registerName(b"terminate"))
    except (OSError, AttributeError, ValueError):
        return False


def _term(pid):
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def close_instances(key, find=None, quit=None, term=None, sleep=time.sleep, timeout=10, force=True):
    """Close an app: first as its Quit menu would, then (`force`) with SIGTERM, on which browsers and
    Steam shut down in order too. Never killed. Returns the PIDs still running ([] when closed)."""
    find = find or (lambda: other_instances(key))
    quit, term = quit or quit_app, term or _term
    asked = False
    for p in find():
        asked = bool(quit(p)) or asked
    for step in ([timeout] if asked else [0]) + ([5] if force else []):
        for _ in range(int(step)):
            if not find():
                return []
            sleep(1)
        if force:
            for p in find():
                term(p)
    return find()


# ---------------------------------------------------------------------------- Tor

def find_tor():
    return _which("tor") or next((p for p in (
        os.path.join(os.path.expanduser(d), "Tor Browser.app", "Contents", *rest)
        for d in APP_DIRS for rest in (("MacOS", "Tor", "tor"), ("Resources", "TorBrowser", "Tor", "tor")))
        if os.access(p, os.X_OK)), None)


def start_tor(run_dir):
    tor = find_tor()
    if not tor:
        sys.exit("netpoke: --tor needs Tor. Install it with Homebrew (brew install tor), or put Tor Browser\n"
                 "         in your Applications folder.")
    path = os.environ.get("PATH", "")
    os.environ["PATH"] = os.path.dirname(tor) + os.pathsep + path      # where winlaunch looks for it
    try:
        return winlaunch.start_tor(run_dir)
    finally:
        os.environ["PATH"] = path


# ---------------------------------------------------------------------------- run

def _on_signal(_num, _frame):
    _ignore_signals()                   # the clean-up that follows must not be interrupted
    raise KeyboardInterrupt


_SIGNALS = [getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n)]


def _ignore_signals():
    try:
        for s in _SIGNALS:
            signal.signal(s, signal.SIG_IGN)
    except ValueError:                  # not the main thread
        pass


def _catch_signals():
    """SIGTERM and SIGHUP (sign-out, a closed Terminal window) clean up as Ctrl-C does."""
    old = {}
    try:
        for s in _SIGNALS:
            if signal.getsignal(s) != signal.SIG_IGN:               # nohup
                old[s] = signal.signal(s, _on_signal)
    except ValueError:
        pass
    return old


def _restore_signals(old):
    for s, h in old.items():
        signal.signal(s, h)


def _open_command(bundle, args):
    """`open` waits (-W) until the app has quit. Links go to the app as documents, the rest as
    arguments."""
    links = [a for a in args if re.match(r"[a-z][a-z0-9+.-]*:", a, re.I)]
    rest = [a for a in args if a not in links]
    return [OPEN, "-W", "-a", bundle, *links, *(["--args", *rest] if rest else [])]


def _already_open(key, name, restart, sysproxy, link):
    """The app is open already: close it (`restart`), or say why it cannot go through netpoke."""
    held = sysproxy.holder()
    if held and not restart:
        sys.exit(f"netpoke: {name} is already open through netpoke (run {held}).\n"
                 "        Nothing to do; it is already using netpoke.")
    if not restart:
        short = next((k for k, v in KNOWN.items() if v.lower() == key), key.removesuffix(".app"))
        sys.exit(f"netpoke: {name} is already open outside netpoke. Quit it completely ({name} menu > Quit),\n"
                 f"        or let netpoke do it: netpoke --restart {shlex.quote(short)}")
    link.update(phase="restarting")
    print(f"netpoke: closing the open {name} to reopen it through netpoke...", file=sys.stderr)
    # Steam may be finishing a download: it gets more time.
    left = close_instances(key, timeout=60 if key == "steam.app" else 15)
    if left:
        sys.exit(f"netpoke: {name} could not be closed. Quit it yourself, then try again.")
    for _ in range(10):                 # a netpoke run that held it ends a moment later
        if not sysproxy.holder():
            break
        time.sleep(1)


def _close_program(cmd, child, bundle):
    """Stop: ask the program this run started to close. "closed", or "left" if it stays open."""
    if bundle:
        key = app_key(bundle)
        return "left" if close_instances(key, timeout=15, force=key in SINGLE_INSTANCE) else "closed"
    for ask, wait in ((lambda: None, 2), (child.terminate, 10), (child.kill, 5)):
        ask()
        try:
            child.wait(wait)
            return "closed"
        except subprocess.TimeoutExpired:
            continue
    return "left"


def run(cmd, cfg, *, tor=False, verbose=False, label=None, force_system=False, hold=False, sd=None,
        info=None, restart=False, cfg_path=None, net=None):
    """Run cmd with its traffic going through netpoke. `hold` (netpoke on): no program, keep the
    Mac's proxy setting on until Ctrl-C or Stop. Returns the exit code."""
    from .frontproxy import FrontProxy
    from .sessionlink import Link
    link = Link.from_env()
    sd = sd or state_dir()
    os.makedirs(sd, exist_ok=True)
    run_dir = tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=winlaunch._runs(sd))
    open(os.path.join(run_dir, ".active"), "w").close()
    if info is not None:
        info["run_dir"] = run_dir
    link.update(pid=os.getpid(), created=winlaunch.process_created(os.getpid()), run_dir=run_dir,
                phase="starting")
    log_path = os.path.join(run_dir, "proxy.log")
    logfh = winlaunch._log_to(log_path, verbose)
    winlaunch._write_last(sd, log_path)

    eff = {**copy.deepcopy(DEFAULTS), **copy.deepcopy(cfg)}
    eff["decoy_names"], eff["relay"] = [], False        # the local relay is for Windows and Linux
    sysproxy = MacProxy(sd, net)
    tor_proc = px = child = bundle = snap = None
    over = threading.Event()
    rc, changed, mode = 0, False, "system"
    old_signals = _catch_signals()
    try:
        if not hold:
            cmd = resolve_cmd(cmd)
            mode, bundle = capture_mode(cmd[0], force_system), app_of(cmd[0])
        try:
            if sysproxy.recover():
                print("netpoke: restored the Mac's proxy setting left by an earlier run.", file=sys.stderr)
        except RuntimeError as e:
            if mode == "system":
                sys.exit(f"netpoke: {e}")
            print(f"netpoke: note: {e}.", file=sys.stderr)
        if bundle:
            key = app_key(bundle)
            if key in SINGLE_INSTANCE and other_instances(key):
                _already_open(key, SINGLE_INSTANCE[key], restart, sysproxy, link)
                if key in CHROMIUM:
                    cmd = cmd + ["--restore-last-session"]          # bring its tabs back
        if tor:
            link.update(phase="tor")
            tor_proc, eff["tunnel_socks5"] = start_tor(run_dir)
        px = FrontProxy(eff, sd)
        px.exclusions = Exclusions(eff.get("exclude"), cfg_path)
        try:
            port = px.start()
        except OSError as e:
            sys.exit(f"netpoke: the local connection service could not start: {e.strerror or e}")
    except BaseException as e:
        # Refused before anything ran: leave no empty run behind (`netpoke report` shows the last 3).
        if tor_proc is not None:
            tor_proc.kill()
        keep = tor and isinstance(e, SystemExit)        # Tor's log says why
        link.update(phase="done", rc=1, run_dir=run_dir if keep else None)
        proxymod.set_log_stream(None)
        logfh.close()
        if keep:
            os.unlink(os.path.join(run_dir, ".active"))
        else:
            shutil.rmtree(run_dir, ignore_errors=True)
        _restore_signals(old_signals)
        if isinstance(e, KeyboardInterrupt):
            return 130
        raise

    link.update(port=port, mode=mode)
    env = dict(os.environ)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env[k] = f"http://127.0.0.1:{port}"
    env["ALL_PROXY"] = env["all_proxy"] = f"socks5h://127.0.0.1:{port}"
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    if mode == "flag":
        # Last on the command line, so it wins over a --proxy-server the user passed.
        cmd = cmd + [f"--proxy-server=socks5://127.0.0.1:{port}", "--proxy-bypass-list=<-loopback>"]
    name = label or ("the Mac's proxy setting" if hold else
                     os.path.basename(bundle or cmd[0]).removesuffix(".app"))
    try:
        if mode == "system":
            for note in sysproxy.notes():
                print(f"netpoke: note: {note}.", file=sys.stderr)
            ensure_restore_agent()
            changed = True
            sysproxy.enable(port, extra=px.exclusions.override_entries())
            threading.Thread(target=winlaunch._follow_exclusions, args=(px.exclusions, sysproxy, over),
                             daemon=True).start()
        if IS_MAC:
            # Which programs connect around the proxy (for `netpoke report`).
            snap = macproc.ConnSnapshot(os.path.join(run_dir, "connections.txt"),
                                        also=[tor_proc.pid] if tor_proc else ()).start()
        if hold:
            print("netpoke: on. Programs that follow the Mac's proxy setting now use netpoke.\n"
                  "         Start Roblox, Steam or a browser normally. Press Ctrl-C to turn it off.",
                  file=sys.stderr)
            link.update(phase="running")
            while not link.stop_requested():
                time.sleep(0.5)
            raise KeyboardInterrupt
        print(f"netpoke: starting {name}" + (" (with Tor)" if tor else "")
              + (" - the Mac's proxy setting is on until it closes" if mode == "system" else ""),
              file=sys.stderr)
        # Started from the desktop app: the program gets no console streams of ours.
        quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                 "stderr": subprocess.DEVNULL} if link.active else {}
        child = subprocess.Popen(_open_command(bundle, cmd[1:]) if bundle else cmd, env=env, **quiet)
        link.update(phase="running", app_pid=child.pid)
        while child.poll() is None and not link.stop_requested():
            time.sleep(0.5)
        if link.stop_requested():
            raise KeyboardInterrupt
        rc = child.returncode
        if bundle:
            if rc and not other_instances(key):
                print(f"netpoke: could not start {name}: macOS could not open it", file=sys.stderr)
            else:
                # Steam and Roblox may update themselves and start again: stay while they run.
                rc = 0
                if not winlaunch.wait_handoff([key], is_running=lambda k: bool(other_instances(k)),
                                              stop=link.stop_requested):
                    raise KeyboardInterrupt
    except KeyboardInterrupt:
        _ignore_signals()
        # A browser started with our proxy, or a command, would be offline without us: close it.
        # An app that follows the Mac's setting can stay, unless the Stop button was used.
        if child is not None and (link.stop_requested() or mode != "system"):
            link.update(phase="stopping")
            print(f"netpoke: stop requested: asking {name} to close...", file=sys.stderr)
            how = _close_program(cmd, child, bundle)
            link.update(app_closed=how)
            if how == "left":
                print(f"netpoke: {name} did not exit; it stays open without netpoke.", file=sys.stderr)
        rc = 130
    except RuntimeError as e:
        print(f"netpoke: {e}", file=sys.stderr)
        rc = 1
    except OSError as e:
        what = f"could not start {name}" if child is None else "stopped"
        print(f"netpoke: {what}: {e.strerror or e}", file=sys.stderr)
        rc = 1
    finally:
        _ignore_signals()
        over.set()
        if changed:
            # First of all, while the proxy still answers: nobody is offline for a moment.
            try:
                sysproxy.disable()
            except (RuntimeError, OSError) as e:
                print(f"netpoke: {e}", file=sys.stderr)
                rc = 1
        if snap is not None:
            snap.stop()
        px.stop()
        if tor_proc is not None:
            tor_proc.kill()
        proxymod.set_log_stream(None)
        logfh.close()
        try:
            os.unlink(os.path.join(run_dir, ".active"))
        except OSError:
            pass
        link.update(phase="done", rc=rc)
        _restore_signals(old_signals)
    if rc not in (0, 130):
        print(f"netpoke: details in {log_path}", file=sys.stderr)
    return rc


# ---------------------------------------------------------------------------- sign-in entry

def app_bundle():
    """The Netpoke.app this Python runs from, or None."""
    for path in (sys.executable or "", os.path.abspath(__file__)):
        b = macproc.bundle_path(path)
        if b and os.path.isfile(os.path.join(b, "Contents", "MacOS", "Netpoke")):
            return b
    return None


def agent_path():
    return os.path.expanduser(f"~/Library/LaunchAgents/{AGENT_LABEL}.plist")


def launch_agent_mode():
    """None, "restore" or "background": what runs when you sign in."""
    try:
        with open(agent_path(), "rb") as fh:
            args = plistlib.load(fh)["ProgramArguments"]
        return "background" if "--background" in args else "restore"
    except Exception:                   # noqa: BLE001 - missing or damaged
        return None


def launch_agent(mode):
    """What Netpoke does when you sign in: None (nothing), "restore" (put back a proxy setting that a
    power cut left behind; no window, nothing stays running) or "background" (open in the menu bar).
    macOS reads the file at the next sign-in. Returns the mode in place."""
    path = agent_path()
    if mode is None:
        try:
            os.unlink(path)
        except OSError:
            pass
        return launch_agent_mode()
    bundle = app_bundle()
    # Translocation: a copy macOS runs from a temporary folder, gone after this run.
    if not bundle or "/AppTranslocation/" in bundle:
        return launch_agent_mode()
    data = plistlib.dumps({
        "Label": AGENT_LABEL,
        "ProgramArguments": [os.path.join(bundle, "Contents", "MacOS", "Netpoke"), f"--{mode}"],
        "RunAtLoad": True, "LimitLoadToSessionType": "Aqua", "ProcessType": "Interactive",
        "AssociatedBundleIdentifiers": [AGENT_LABEL]})      # shown as Netpoke in Login Items
    try:
        with open(path, "rb") as fh:
            if fh.read() == data:
                return mode             # unchanged: macOS would announce it again
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    return mode


def ensure_restore_agent():
    """At least "restore" while the setting is on; also follows an app that was moved."""
    try:
        launch_agent(launch_agent_mode() or "restore")
    except OSError as e:
        print(f"netpoke: note: could not add the sign-in entry that puts the proxy setting back after a power "
              f"cut: {e.strerror or e}.", file=sys.stderr)


# ---------------------------------------------------------------------------- commands

def turn_off(sd=None, net=None, stop=False):
    """netpoke off. Without a terminal (the sign-in entry) it says nothing when nothing is left over.
    `stop`: also end a run that is still going (its app has crashed, so nothing on screen shows it)."""
    sp = MacProxy(sd or state_dir(), net)
    holder = sp.holder()
    if holder and stop:
        with contextlib.suppress(OSError):
            os.kill(holder, signal.SIGTERM)             # it puts everything back, as after Ctrl-C
        for _ in range(1320):           # it may be asking for a password
            if not sp.holder():
                break
            time.sleep(0.5)
        holder = sp.holder()
    if holder:
        print(f"netpoke: a netpoke run (process {holder}) is holding the proxy setting; turn it off in the "
              "Netpoke app,\n         or press Ctrl-C in its window.", file=sys.stderr)
        return 1
    try:
        undone = sp.recover(others=True)
    except RuntimeError as e:
        print(f"netpoke: {e}", file=sys.stderr)
        return 1
    if undone:
        print("netpoke: the Mac's proxy setting is back to what it was.")
    elif sys.stdout and sys.stdout.isatty():
        print("netpoke: nothing to undo; the Mac's proxy setting is not changed by netpoke.")
    return 0


def uninstall(net=None):
    rc = turn_off(net=net)
    if rc:
        return rc
    launch_agent(None)
    print("netpoke: the sign-in entry is removed. To finish, quit Netpoke and drag it from Applications to the "
          f"Trash.\n         Your settings stay in {os.path.dirname(config_path())}")
    return 0


def doctor(cfg_path, net=None):
    def line(mark, name, text):
        print(f"  {mark:3}  {name:9} {text}")

    ok = sys.version_info >= (3, 10)
    line("ok" if ok else "OLD", "Python", sys.version.split()[0] + ("" if ok else "  -> install 3.10+"))
    sp = MacProxy(state_dir(), net)
    try:
        now = sp.read(sp.services())
        line("ok", "Network", f"{len(now)} network services: {', '.join(now)}")
        for n, st in now.items():
            on = {f"{st[k]['server']}:{st[k]['port']}" for k in ("web", "secure", "socks") if st[k]["on"]} if st else ()
            if st is None:
                line("!!", "Proxy", f"{n}: macOS did not show its proxy setting")
            elif on:
                line("--", "Proxy", f"{n}: {', '.join(sorted(on))}")
            if st and any(st[k]["login"] for k in ("web", "secure")):
                line("!!", "Proxy", f"{n}: needs a password, so `netpoke on` cannot replace it")
    except RuntimeError as e:
        ok = False
        line("!!", "Network", str(e))
    if sp.leftover():
        line("!!", "Leftover", "an earlier run did not put the Mac's proxy setting back. Run: netpoke off")
    if not sp.net.is_admin():
        line("--", "Password", "you are not an administrator of this Mac: macOS asks for an administrator's "
                               "password\n                 when netpoke turns on or off")
    mode = launch_agent_mode()
    line("ok" if mode else "--", "Sign-in", {None: "nothing starts when you sign in",
         "restore": "puts the proxy setting back after a power cut",
         "background": "Netpoke starts in the menu bar"}[mode])
    steam, roblox, tor = find_steam(), find_roblox(), find_tor()
    line("ok" if tor else "--", "Tor", f"--tor available ({tor})" if tor else "optional, for --tor (brew install tor)")
    line("ok" if steam else "--", "Steam", steam or "not found (netpoke steam needs it)")
    line("ok" if roblox else "--", "Roblox", roblox or "not found (netpoke roblox needs it)")
    cfg = load_config(cfg_path)
    print(f"Config:  {cfg_path}  ({len(cfg.get('rules', []))} blocked sites, {len(cfg.get('apps') or {})} apps)")
    print(f"State:   {state_dir()}")
    print("\nAll set." if ok else "\nFix the item above, then try again.")
    return 0 if ok else 1

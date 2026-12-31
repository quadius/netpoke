"""The Mac's proxy setting: pointed at netpoke while it is on, and put back exactly as it was.

macOS keeps one proxy setting per network service (Wi-Fi, a USB adapter, a VPN). It is read and
changed with Apple's own networksetup. What was there is saved to a file before anything changes, and
several things undo a change that was left behind, because a setting that points to a netpoke that is
gone takes every program offline:

  the run itself       Ctrl-C, Stop, sign-out (SIGTERM) and any error
  the watchdog         a small process of its own that waits for the run to end (kill -9, a crash)
  the sign-in entry    maclaunch.launch_agent: after a power cut
  the next netpoke     every command that uses the setting looks for leftovers first

Undoing only touches what netpoke set: another program's proxy is never overwritten.
"""
import contextlib
import json
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import time
from concurrent.futures.thread import ThreadPoolExecutor

try:
    import fcntl
except ImportError:                     # Windows: this module is only imported there, never used
    fcntl = None

NETWORKSETUP = "/usr/sbin/networksetup"
HOST = "127.0.0.1"
# Addresses that never go through netpoke: this Mac, the local network, and macOS's own "is there a
# sign-in page?" check. The user's excluded sites and the exceptions already there are added.
BYPASS = ["localhost", "127.0.0.1", "::1", "*.local", "169.254/16", "10.0.0.0/8", "172.16.0.0/12",
          "192.168.0.0/16", "captive.apple.com"]
# Goes into the exceptions with ours (no such site can exist): the setting belongs to the whole Mac, but
# the backup to one user, and this tells another user's netpoke whose proxy it sees.
MARK = "netpoke.invalid"
BYPASS.append(MARK)
WHERE = "System Settings > Network > your network > Details > Proxies"


class Cancelled(RuntimeError):
    """The administrator's password was asked for and not given."""


# ---------------------------------------------------------------------------- macOS

class Net:
    """The few macOS commands needed, behind an interface tests can replace."""

    def run(self, args, timeout=30):
        """networksetup with these arguments: (exit code, output). It reports errors on stdout."""
        try:
            r = subprocess.run([NETWORKSETUP, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return 255, f"** Error: {e}"
        return r.returncode, r.stdout.decode("utf-8", "surrogateescape")

    def admin(self, script, prompt, timeout=600):
        """Run a shell script as administrator: macOS asks for the password once. The script goes
        in as an argument, so nothing has to be quoted for AppleScript."""
        cmd = ["/usr/bin/osascript", "-e", "on run argv", "-e",
               "do shell script (item 1 of argv) with prompt (item 2 of argv) with administrator privileges",
               "-e", "end run", script, prompt]
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return 255, str(e)
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def effective(self):
        """The proxy setting in force now, all sources combined (`scutil --proxy`)."""
        try:
            out = subprocess.run(["/usr/sbin/scutil", "--proxy"], stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=10).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            return {}
        return parse_effective(out)

    def is_admin(self):
        return 80 in os.getgroups()     # the "admin" group

    def watchdog(self, sd, pid, created):
        """Start the process that puts the setting back if `pid` ends without doing so. Returns
        once it is watching: from then on kill -9 is safe."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(
            [root, *filter(None, [os.environ.get("PYTHONPATH")])]), "PYTHONDONTWRITEBYTECODE": "1"}
        p = subprocess.Popen([sys.executable, "-m", "netpoke.macproxy", "--watch", str(pid),
                              json.dumps(created), os.path.abspath(sd)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env=env, cwd="/", start_new_session=True)
        with p.stdout:
            ready = select.select([p.stdout], [], [], 30)[0] and p.stdout.readline().startswith(b"ready")
        if not ready:
            p.kill()
            raise RuntimeError("the helper that puts the Mac's proxy setting back after a crash did not "
                               "start, so nothing was changed. Try again")
        return p


def parse_effective(text):
    """The top level of `scutil --proxy`: {"HTTPSEnable": "1", "HTTPSProxy": ...}."""
    return dict(m.groups() for m in re.finditer(r"^ {2}(\w+) : (?!<)(.*)$", text, re.M))


def _fields(text):
    return {k.strip(): v.strip() for k, _, v in (ln.partition(":") for ln in text.splitlines())}


def parse_proxy(text):
    """-getwebproxy, -getsecurewebproxy, -getsocksfirewallproxy; None if that was no answer."""
    f = _fields(text)
    if f.get("Enabled") not in ("Yes", "No"):
        return None
    server, port = f.get("Server", ""), f.get("Port", "")
    return {"on": f["Enabled"] == "Yes", "server": "" if server == "(null)" else server,
            "port": int(port) if port.isdigit() else 0,
            "login": f.get("Authenticated Proxy Enabled", "0") not in ("0", "No", "")}


def parse_pac(text):
    f = _fields(text)
    if f.get("Enabled") not in ("Yes", "No"):
        return None
    url = f.get("URL", "")
    return {"on": f["Enabled"] == "Yes", "url": "" if url == "(null)" else url}


def parse_bypass(text):
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return [] if any(re.match(r"There aren.{1,3}t any bypass domains", ln) for ln in lines) else lines


def parse_services(text):
    """-listallnetworkservices: [(name, enabled)]. A star marks a disabled one."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if lines and lines[0].startswith("An asterisk"):
        lines = lines[1:]
    return [(ln.removeprefix("*"), not ln.startswith("*")) for ln in lines]


def _failed(rc, out):
    return rc != 0 or "** Error" in out


def _needs_admin(rc, out):
    return rc == 14 or "requires admin privileges" in out.lower()


# ---------------------------------------------------------------------------- what to change

GET = {"web": "-getwebproxy", "secure": "-getsecurewebproxy", "socks": "-getsocksfirewallproxy",
       "pac": "-getautoproxyurl", "discovery": "-getproxyautodiscovery", "bypass": "-getproxybypassdomains"}
SET = {"web": "-setwebproxy", "secure": "-setsecurewebproxy"}
STATE = {"web": "-setwebproxystate", "secure": "-setsecurewebproxystate",
         "socks": "-setsocksfirewallproxystate", "pac": "-setautoproxystate",
         "discovery": "-setproxyautodiscovery"}
OFF = {"on": False, "server": "", "port": 0, "login": False}


def _set_bypass(name, entries):
    return ["-setproxybypassdomains", name, *(entries or ["Empty"])]


def bypass_list(theirs, extra=()):
    """Ours, the user's excluded sites, and the exceptions the user already had."""
    return list(dict.fromkeys([*BYPASS, *(x.strip("[]") for x in extra), *theirs]))


def enable_commands(name, was, port, bypass):
    out = [_set_bypass(name, bypass)]
    for key in ("pac", "socks"):        # a PAC file or SOCKS proxy would win over ours for some programs
        if was[key]["on"]:
            out.append([STATE[key], name, "off"])
    if was["discovery"]:
        out.append([STATE["discovery"], name, "off"])
    return out + [[SET[key], name, HOST, str(port)] for key in SET]        # this also turns it on


def is_ours(proxy, port):
    """Does this proxy setting lead to the netpoke run that had `port`? (On without a server: an
    undo of ours that was cut short.)"""
    return proxy["on"] and (proxy["server"] == "" or (proxy["server"] == HOST and proxy["port"] == port))


def _restore_proxy(key, name, was):
    # -setwebproxy always turns the proxy on, so a disabled one is switched off after it.
    out = [[SET[key], name, was["server"], str(was["port"])]]
    return out if was["on"] else out + [[STATE[key], name, "off"]]


def undo_commands(name, was, now, port, written, again=False):
    """What puts one service back: (commands, did another program take over?). Only what still is as
    netpoke set it changes; after another program took over, only a proxy that leads to us does.
    `again`: an earlier undo may have been cut short between putting a disabled proxy's address back
    (which turns it on) and switching it off."""
    def ours(k):
        return is_ours(now[k], port) or (again and now[k] == {**was[k], "on": True})

    foreign = (any(now[k]["on"] and now[k] != was[k] and not ours(k) for k in SET)
               or any(now[k]["on"] and now[k] != was[k] for k in ("socks", "pac"))
               or (now["discovery"] and not was["discovery"]))
    cmds = []
    for key in SET:
        if now[key] != was[key] and ours(key):
            cmds += _restore_proxy(key, name, was[key])
    if not foreign:
        if was["pac"]["on"] and not now["pac"]["on"]:
            if now["pac"]["url"] != was["pac"]["url"]:
                cmds.append(["-setautoproxyurl", name, was["pac"]["url"]])
            cmds.append([STATE["pac"], name, "on"])
        if was["socks"]["on"] and not now["socks"]["on"]:
            cmds.append([STATE["socks"], name, "on"])
        if was["discovery"] and not now["discovery"]:
            cmds.append([STATE["discovery"], name, "on"])
    back = now["bypass"]
    if any(set(back) == set(w) for w in written):
        back = was["bypass"]
    elif not foreign:                   # edited meanwhile: take only our own entries out again
        ours = {x for w in written for x in w}
        back = [x for x in was["bypass"] if x in back] + [x for x in back if x not in ours]
    if back != now["bypass"]:
        cmds.append(_set_bypass(name, back))
    return cmds, foreign


# ---------------------------------------------------------------------------- the setting

def _created(pid):
    if sys.platform == "darwin":
        from .macproc import process_created
    else:
        from .winlaunch import process_created          # tests on Linux
    return process_created(pid)


def _same_process(pid, created):
    """Is this the process that was meant? Strict: after a restart its number may belong to a
    system process, and taking that for a running netpoke would leave the Mac offline."""
    try:
        os.kill(pid, 0)
    except (OSError, TypeError, OverflowError):
        return False
    return _created(pid) == created


def _read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
        fh.flush()
        _to_disk(fh.fileno())
    os.replace(tmp, path)
    folder = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        _to_disk(folder)
    finally:
        os.close(folder)


def _to_disk(fd):
    """It must be there after a power cut. On a Mac, fsync alone leaves it in the drive's own cache."""
    try:
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except (AttributeError, OSError):
        with contextlib.suppress(OSError):
            os.fsync(fd)


def _answers(port):
    import socket
    try:
        socket.create_connection((HOST, port), timeout=2).close()
        return True
    except (OSError, OverflowError):
        return False


def _unlink(path):
    with contextlib.suppress(OSError):
        os.unlink(path)


class MacProxy:
    """The counterpart of winlaunch.SystemProxy, with the same interface."""

    def __init__(self, sd, net=None):
        self.sd = sd
        self.backup = os.path.join(sd, "system-proxy-backup.json")
        # Services of another network location (Apple menu > Location) can only be changed while that
        # location is in use: what is still to be put back there waits here.
        self.elsewhere = os.path.join(sd, "system-proxy-other-locations.json")
        self.net = net or Net()

    # ---- reading

    def services(self, disabled=False):
        rc, out = self.net.run(["-listallnetworkservices"])
        names = [] if _failed(rc, out) else [n for n, on in parse_services(out) if on or disabled]
        if not names:
            raise RuntimeError("macOS did not list this Mac's network services, so its proxy setting "
                               "cannot be read")
        return names

    def read(self, names):
        """{service: its proxy settings}; None for a service that cannot be read."""
        def one(job):
            name, key = job
            rc, out = self.net.run([GET[key], name])
            if key == "bypass":
                entries = parse_bypass(out)
                return None if entries and _failed(rc, out) else entries
            if _failed(rc, out):
                return None
            if key == "discovery":
                return out.strip().endswith(": On")
            return parse_pac(out) if key == "pac" else parse_proxy(out)

        jobs = [(n, k) for n in names for k in GET]
        with ThreadPoolExecutor(8) as pool:             # each command takes a moment
            got = dict(zip(jobs, pool.map(one, jobs)))
        out = {n: {k: got[n, k] for k in GET} for n in names}
        return {n: None if any(v is None for v in st.values()) else st for n, st in out.items()}

    def _location(self):
        rc, out = self.net.run(["-getcurrentlocation"])
        return "" if _failed(rc, out) else out.strip()

    def holder(self):
        """PID of a live netpoke run that holds the setting, or None."""
        data = _read_json(self.backup)
        pid = data.get("pid") if isinstance(data, dict) else None
        return pid if pid and pid != os.getpid() and _same_process(pid, data.get("created")) else None

    def notes(self):
        """Things the user should know before the setting is changed."""
        out = []
        try:
            now = [st for st in self.read(self.services()).values() if st]
        except RuntimeError:
            return out                  # enable() says what is wrong
        on = {f"{st[k]['server']}:{st[k]['port']}": 1 for st in now for k in SET if st[k]["on"]}
        if on:
            out.append(f"your proxy setting ({', '.join(on)}) is replaced while netpoke runs and put "
                       "back afterwards")
        if any(st["pac"]["on"] or st["discovery"] for st in now):
            out.append("your automatic proxy configuration is switched off while netpoke runs and put "
                       "back afterwards")
        if not self.net.is_admin():
            out.append("macOS asks for an administrator's password when netpoke turns on, and again "
                       "when it turns off")
        return out

    # ---- changing

    @contextlib.contextmanager
    def _lock(self):
        """One at a time: the run, the watchdog and a new run may all want to put things back."""
        os.makedirs(self.sd, exist_ok=True)
        with open(os.path.join(self.sd, "system-proxy.lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)              # released when closed, or when we die
            yield

    def _apply(self, cmds, prompt, undo=None):
        """Run networksetup commands; if macOS wants an administrator, all of them in one go after
        one password question. `undo`: stop at the first failure (and run these, as administrator);
        None: do as many as possible. True if the password was needed."""
        for args in cmds:
            rc, out = self.net.run(args)
            if _needs_admin(rc, out):
                break
            if undo is not None and _failed(rc, out):
                raise RuntimeError(f"macOS did not accept the proxy setting for {args[1]} "
                                   f"({' '.join(out.split())[:200]})")
        else:
            return False
        line = [shlex.join([NETWORKSETUP, *a]) for a in cmds]
        if undo is None:
            script = "; ".join([*line, "exit 0"])
        else:
            script = " && ".join(line) + " || { " + "; ".join(
                [*(shlex.join([NETWORKSETUP, *a]) for a in undo), "exit 1"]) + "; }"
        rc, out = self.net.admin(script, prompt)
        if rc != 0:
            if "-128" in out:
                raise Cancelled("the administrator's password was not given")
            raise RuntimeError(f"macOS did not accept the proxy setting ({' '.join(out.split())[:200]})")
        return True

    def enable(self, port, extra=()):
        with self._lock():
            if self.holder():
                raise RuntimeError("another netpoke run is using the Mac's proxy setting; close it first")
            self._recover()
            saved = {n: st for n, st in self.read(self.services()).items() if st}
            if not saved:
                raise RuntimeError("macOS did not show this Mac's proxy setting, so netpoke will not change it")
            for st in saved.values():
                self._not_another_users(st)
            locked = [n for n, st in saved.items() if any(st[k]["login"] for k in SET)]
            if locked:
                raise RuntimeError(f"the proxy set for {', '.join(locked)} needs a user name and password, and "
                                   "netpoke could not put those back afterwards. Nothing was changed. To use "
                                   f"netpoke, remove that proxy first ({WHERE})")
            bypass = {n: bypass_list(st["bypass"], extra) for n, st in saved.items()}
            pid = os.getpid()
            data = {"pid": pid, "created": _created(pid), "port": port, "location": self._location(),
                    "services": saved, "written": {n: [b] for n, b in bypass.items()}, "admin": False}
            _write_json(self.backup, data)
            try:
                self.net.watchdog(self.sd, pid, data["created"])
                cmds = [c for n, st in saved.items() for c in enable_commands(n, st, port, bypass[n])]
                undo = [c for n, st in saved.items() for c in undo_commands(
                    n, st, {**st, "bypass": bypass[n], "web": _us(port), "secure": _us(port),
                            "pac": {**st["pac"], "on": False}, "socks": {**st["socks"], "on": False},
                            "discovery": False}, port, [bypass[n]])[0]]
                if self._apply(cmds, "Netpoke needs an administrator's password to turn on the Mac's proxy "
                                     "setting.", undo):
                    data["admin"] = True
                    _write_json(self.backup, data)
                self._verify(saved, port)
            except BaseException as e:  # also Ctrl-C: a half-made change never stays
                why = str(e)
                if isinstance(e, Cancelled):
                    why = "you did not enter an administrator's password, so netpoke stays off and nothing changed"
                try:
                    self._restore(data)
                except RuntimeError as again:
                    why += f". {again}"
                if isinstance(e, (RuntimeError, OSError)):
                    raise RuntimeError(why) from e
                raise

    @staticmethod
    def _not_another_users(st):
        """The proxy found may be the netpoke of another user of this Mac. A running one is respected;
        a dead one is no setting to go back to."""
        ports = [st[k]["port"] for k in SET if st[k]["on"] and st[k]["server"] == HOST]
        if MARK not in st["bypass"]:
            return
        if any(_answers(p) for p in ports):
            raise RuntimeError("netpoke is already on for another user of this Mac; turn it off there first")
        if ports:
            st["web"], st["secure"] = dict(OFF), dict(OFF)
        st["bypass"] = [x for x in st["bypass"] if x not in BYPASS or x in ("*.local", "169.254/16")]

    def _verify(self, saved, port, wait=8):
        now = self.read(list(saved))
        for n, st in now.items():
            if not st or not all(st[k]["on"] and st[k]["server"] == HOST and st[k]["port"] == port for k in SET) \
                    or st["pac"]["on"] or st["socks"]["on"] or st["discovery"]:
                raise RuntimeError(f"macOS did not accept the proxy setting for {n} (a profile from work or "
                                   "school, or another program, may control it)")
        for left in range(wait * 4, -1, -1):            # macOS needs a moment to put it into force
            eff = self.net.effective()
            other = eff.get("ProxyAutoConfigEnable") == "1" or (
                eff.get("HTTPSEnable") == "1" and
                (eff.get("HTTPSProxy"), eff.get("HTTPSPort")) != (HOST, str(port)))
            if not other:
                return
            if left:
                time.sleep(0.25)
        raise RuntimeError("macOS did not accept the proxy setting (a VPN, or a profile from work or school, "
                           "controls it)")

    def update_override(self, extra):
        """The excluded sites changed while netpoke is on. Never asks for a password: netpoke itself
        also leaves excluded sites alone, so this only saves a detour."""
        with self._lock():
            data = _read_json(self.backup)
            if not data or data.get("pid") != os.getpid() or data.get("admin") \
                    or self._location() != data["location"]:
                return False
            cmds = []
            for n, st in self.read(list(data["services"])).items():
                if st and any(is_ours(st[k], data["port"]) for k in SET):
                    new = bypass_list(data["services"][n]["bypass"], extra)
                    # Known before it is written, so it is undone even if we die in between.
                    data["written"][n] = [*data["written"][n][-9:], new]
                    cmds.append(_set_bypass(n, new))
            _write_json(self.backup, data)
            return bool(cmds) and not any([_failed(*self.net.run(c)) for c in cmds])

    # ---- putting back

    def _undo(self, data):
        """Put one saved setting back. False if another program had changed it meanwhile (then its
        setting stays). RuntimeError if something still leads to netpoke afterwards."""
        port, written, saved = data["port"], data["written"], data["services"]
        again = data.get("undoing", False)
        names = self.services(disabled=True)
        now = self.read(names)
        gone = [n for n in saved if n not in names]
        cmds, foreign, was = [], False, dict(saved)
        for n in names:
            st = now[n]
            if st is None:
                continue
            if n not in saved:          # renamed while netpoke was on?
                if not any(is_ours(st[k], port) and st[k]["server"] for k in SET):
                    continue
                was[n] = saved[gone[0]] if len(gone) == 1 else {**st, "web": OFF, "secure": OFF}
            c, f = undo_commands(n, was[n], st, port, written.get(n) or written.get(gone[0] if gone else n) or [],
                                 again)
            cmds += c
            foreign |= f
        prompt = ("Netpoke needs an administrator's password to put the Mac's proxy setting back. Without it, "
                  "websites and apps may not open.")
        if cmds:
            if not again and os.path.exists(self.backup):
                data["undoing"] = True
                _write_json(self.backup, data)
            self._apply(cmds, prompt)
            touched = list(dict.fromkeys(c[1] for c in cmds))
            left = self._left(touched, was, port)
            if left:                    # the old value was refused: at least no longer us
                self._apply(left + [[STATE[k], c[1], "off"] for c in left for k in SET if c[0] == SET[k]], prompt)
                if self._left(touched, was, port):
                    raise RuntimeError("macOS did not change it")
        if any(now.get(n, 0) is None for n in saved):
            raise RuntimeError("macOS did not show the setting of every network service")
        return not foreign

    def _left(self, names, was, port):
        """What still has to be done to put these services back (a stale exception list harms nobody)."""
        out = []
        for n, st in self.read(names).items():
            if st is None:
                raise RuntimeError(f"macOS did not show the setting of {n}")
            out += [c for c in undo_commands(n, was[n], st, port, [], True)[0] if c[0] != "-setproxybypassdomains"]
        return out

    def _restore(self, data):
        here = self._location()
        if here and data["location"] and here != data["location"]:
            _write_json(self.elsewhere, [*(_read_json(self.elsewhere) or []), data])
            print(f"netpoke: you switched to another network location. The proxy setting of \"{data['location']}\" "
                  "is put back\n        when you open Netpoke in that location again.", file=sys.stderr)
            _unlink(self.backup)
            return True
        try:
            done = self._undo(data)
        except RuntimeError as e:
            raise type(e)(f"the Mac's proxy setting could not be put back ({e}). Websites and apps may stay "
                          "offline until it is: open Netpoke again, or switch off the web proxies yourself "
                          f"in {WHERE}") from e
        _unlink(self.backup)
        return done

    def _recover(self):
        undone = False
        if os.path.exists(self.backup):
            data = _read_json(self.backup)
            try:
                undone = self._restore(data)
            except (TypeError, KeyError, AttributeError):       # a damaged file
                undone = self._drop_dead()
                _unlink(self.backup)
        waiting = _read_json(self.elsewhere)
        if waiting:
            here = self._location()
            rc, out = self.net.run(["-listlocations"])
            known = None if _failed(rc, out) else out.splitlines()
            for data in list(waiting):
                if data["location"] == here:
                    undone |= self._undo(data)
                elif known is None or data["location"] in known:
                    continue
                waiting.remove(data)
                _write_json(self.elsewhere, waiting)
        if waiting is not None and not waiting:
            _unlink(self.elsewhere)
        return undone

    def _drop_dead(self, marked=False):
        """Without a readable backup: switch off proxies on this Mac that nothing answers on
        (`marked`: only those that a netpoke, perhaps another user's, has set)."""
        cmds = [[STATE[k], n, "off"] for n, st in self.read(self.services(disabled=True)).items()
                if st and (not marked or MARK in st["bypass"])
                for k in SET if st[k]["on"] and st[k]["server"] == HOST and not _answers(st[k]["port"])]
        if cmds:
            self._apply(cmds, "Netpoke needs an administrator's password to put the Mac's proxy setting back.")
        return bool(cmds)

    def recover(self, others=False):
        """Undo a setting left behind by a run that no longer exists. True if something was undone.
        RuntimeError if it could not be (it is tried again next time). `others`: also switch off what
        a dead netpoke of another user left."""
        if not others and not os.path.exists(self.backup) and not os.path.exists(self.elsewhere):
            return False                # the usual case: nothing is started, nothing is read
        with self._lock():
            if self.holder():
                return False
            undone = self._recover()
            if others:
                with contextlib.suppress(RuntimeError):         # not ours to answer for
                    undone |= self._drop_dead(marked=True)
            return undone

    _leftover, _leftover_at = False, float("-inf")

    def leftover(self):
        """Is there something to put back here and now? (Asked often: looked at every 5 s.)"""
        if os.path.exists(self.backup):
            return not self.holder()
        if not os.path.exists(self.elsewhere):
            return False
        cls, now = type(self), time.monotonic()
        if now - cls._leftover_at > 5:
            here = self._location()
            cls._leftover = any(d.get("location") == here for d in _read_json(self.elsewhere) or [])
            cls._leftover_at = now
        return cls._leftover

    def disable(self):
        if not os.path.exists(self.backup):
            return
        with self._lock():
            data = _read_json(self.backup)
            if not isinstance(data, dict) or data.get("pid") != os.getpid():
                return
            if not self._restore(data):
                print("netpoke: another program changed the Mac's proxy setting while netpoke ran; "
                      "left it as that program set it.", file=sys.stderr)


def _us(port):
    return {"on": True, "server": HOST, "port": port, "login": False}


# ---------------------------------------------------------------------------- watchdog

def _wait_end(pid, created):
    """Return when that process has ended, however it did."""
    kq = None
    if hasattr(select, "kqueue"):       # macOS tells at once; the regular look is a second net
        kq = select.kqueue()
        try:
            kq.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                      select.KQ_NOTE_EXIT)], 0)
        except OSError:
            kq = None                   # already gone, or not watchable
    while _same_process(pid, created):
        if kq is None:
            time.sleep(1)
        elif kq.control(None, 1, 30):
            return


def _watch_locations(sp, pause):
    """The user switched to another network location while netpoke was on: put the old one back as soon
    as it is in use again. One process does that."""
    if not os.path.exists(sp.elsewhere):
        return 0
    with open(os.path.join(sp.sd, "system-proxy-watch.lock"), "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0
        while os.path.exists(sp.elsewhere):
            time.sleep(pause)
            try:
                sp.recover()
            except Cancelled:
                return 1                # the page offers it again
            except (RuntimeError, OSError):
                pass
    return 0


def watch(pid, created, sd, net=None, out=None):
    for name in ("SIGTERM", "SIGHUP", "SIGINT"):        # at sign-out: finish the work first
        signal.signal(getattr(signal, name), signal.SIG_IGN)
    _same_process(pid, created)         # everything is loaded now, should the app be deleted meanwhile
    with contextlib.suppress(OSError):
        print("ready", file=out or sys.stdout, flush=True)
    _wait_end(pid, created)
    for _ in range(20):                 # the last moments of a process that was killed
        if not _same_process(pid, created):
            break
        time.sleep(0.1)
    sp = MacProxy(sd, net)
    for attempt in range(3):
        try:
            sp.recover()
            return _watch_locations(sp, 15 if net is None else 0.05)
        except Cancelled:
            break
        except (RuntimeError, OSError):
            time.sleep(2)
    if net is None:
        subprocess.run(["/usr/bin/osascript", "-e", 'display alert "Netpoke" message "The Mac\'s proxy setting '
                        'was not put back, so websites and apps may not open. Open Netpoke again to fix it."'],
                       stdin=subprocess.DEVNULL, capture_output=True)
    return 1


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--watch":
        sys.exit(watch(int(sys.argv[2]), json.loads(sys.argv[3]), sys.argv[4]))

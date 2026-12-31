"""The Mac launcher and its proxy setting, with a fake networksetup (runs on Linux and macOS)."""
import json
import os
import plistlib
import shlex
import signal
import subprocess
import sys
import threading
import time

import pytest

if sys.platform == "win32":
    pytest.skip("needs POSIX", allow_module_level=True)

from netpoke import cli, maclaunch, macproxy, report  # noqa: E402
from netpoke.macproxy import BYPASS, MacProxy  # noqa: E402

ODD = "Käthe's \"USB\" $(x) LAN"


def service(**kw):
    return {"web": [False, "", 0, 0], "secure": [False, "", 0, 0], "socks": [False, "", 0, 0],
            "pac": [False, None], "discovery": False, "bypass": ["*.local", "169.254/16"], "enabled": True, **kw}


class FakeNet:
    """networksetup as macOS answers it: errors on stdout, -setwebproxy also turns the proxy on."""
    KIND = {"webproxy": "web", "securewebproxy": "secure", "socksfirewallproxy": "socks"}

    def __init__(self, services, admin=True, password=True):
        self.s, self.is_adm, self.password = services, admin, password
        self.loc, self.locations = "Automatic", {"Automatic": services}
        self.calls, self.prompts, self.root = [], [], False
        self.refuse = lambda args: False
        self.eff = {}
        self.watched = []
        self.hook = None

    def is_admin(self):
        return self.is_adm

    def effective(self):
        return self.eff

    def watchdog(self, sd, pid, created):
        self.watched.append((pid, created))

    def admin(self, script, prompt):
        self.prompts.append(prompt)
        if not self.password:
            return 1, "execution error: User canceled. (-128)"
        self.root = True
        try:
            r = subprocess.run(["/bin/sh", "-c", script.replace("/usr/sbin/networksetup", "echo_args")],
                               capture_output=True, text=True, env={**os.environ, "PATH": self._shim()})
            for ln in r.stdout.splitlines():
                assert self.run(json.loads(ln))[0] == 0
            return r.returncode, r.stdout + r.stderr
        finally:
            self.root = False

    def _shim(self):
        import tempfile
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "echo_args"), "w") as fh:
            fh.write(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        os.chmod(fh.name, 0o755)
        return d

    def run(self, args):
        self.calls.append(args)
        if self.hook:
            self.hook(args)
        cmd, rest = args[0], args[1:]
        if cmd == "-listallnetworkservices":
            return 0, "An asterisk (*) denotes that a network service is disabled.\n" + "".join(
                ("" if s["enabled"] else "*") + n + "\n" for n, s in self.s.items())
        if cmd == "-getcurrentlocation":
            return 0, self.loc + "\n"
        if cmd == "-listlocations":
            return 0, "".join(x + "\n" for x in self.locations)
        if rest[0] not in self.s:
            return 4, f"{rest[0]} is not a recognized network service.\n** Error: The parameters were not valid.\n"
        s = self.s[rest[0]]
        if cmd.startswith("-set"):
            if not self.is_adm and not self.root:
                return 14, "** Error: Command requires admin privileges.\n"
            if self.refuse(args):
                return 5, "** Error: The amount of memory was exceeded.\n"
        for name, key in self.KIND.items():
            if cmd == "-get" + name:
                on, server, port, auth = s[key]
                return 0, (f"Enabled: {'Yes' if on else 'No'}\nServer: {server}\nPort: {port}\n"
                           f"Authenticated Proxy Enabled: {auth}\n")
            if cmd == f"-set{name}":
                s[key] = [True, rest[1], int(rest[2]), 0]
                return 0, ""
            if cmd == f"-set{name}state":
                s[key] = [rest[1] == "on", *s[key][1:]]
                return 0, ""
        if cmd == "-getautoproxyurl":
            return 0, f"URL: {s['pac'][1] or '(null)'}\nEnabled: {'Yes' if s['pac'][0] else 'No'}\n"
        if cmd == "-setautoproxystate":
            s["pac"] = [rest[1] == "on", s["pac"][1]]
        elif cmd == "-setautoproxyurl":
            s["pac"] = [True, rest[1]]
        elif cmd == "-getproxyautodiscovery":
            return 0, f"Auto Proxy Discovery: {'On' if s['discovery'] else 'Off'}\n"
        elif cmd == "-setproxyautodiscovery":
            s["discovery"] = rest[1] == "on"
        elif cmd == "-getproxybypassdomains":
            return 0, "\n".join(s["bypass"]) + "\n" if s["bypass"] else \
                f"There aren't any bypass domains set on {rest[0]}.\n"
        elif cmd == "-setproxybypassdomains":
            s["bypass"] = [] if rest[1:] == ["Empty"] else rest[1:]
        else:
            raise AssertionError(cmd)
        return 0, ""

    def sets(self):
        return [c for c in self.calls if c[0].startswith("-set")]


def snap(services):
    return json.loads(json.dumps(services))


def mac(tmp_path, **kw):
    services = {
        "Wi-Fi": service(),
        ODD: service(web=[True, "proxy.corp", 3128, 0], secure=[False, "old.corp", 1, 0], bypass=[]),
        "Ethernet": service(pac=[True, "http://wpad/x y.pac"], discovery=True, socks=[True, "s", 1080, 1],
                            bypass=["intra.example"]),
        "Off": service(enabled=False)}
    net = FakeNet(services, **kw)
    return net, MacProxy(str(tmp_path / "state"), net), snap(services)


def orphan(sp):
    """As after kill -9: the backup names a process that no longer exists."""
    data = json.load(open(sp.backup))
    data["pid"] = 2 ** 22 + 5
    json.dump(data, open(sp.backup, "w"))


@pytest.mark.parametrize("admin", [True, False])
def test_everything_is_put_back(tmp_path, admin):
    net, sp, before = mac(tmp_path, admin=admin)
    sp.enable(4321, extra=["example.edu", "*.example.edu", "[2001:db8::1]"])
    for name in ("Wi-Fi", ODD, "Ethernet"):
        s = net.s[name]
        assert s["web"] == s["secure"] == [True, "127.0.0.1", 4321, 0]
        assert not s["pac"][0] and not s["discovery"] and not s["socks"][0]
        assert set(BYPASS) | {"example.edu", "*.example.edu", "2001:db8::1"} <= set(s["bypass"])
    assert "intra.example" in net.s["Ethernet"]["bypass"]           # the user's own exception stays
    assert net.s["Off"] == before["Off"]
    assert net.watched and net.watched[0][0] == os.getpid()
    sp.disable()
    assert net.s == before and not os.path.exists(sp.backup)
    assert len(net.prompts) == (0 if admin else 2)                  # one question each way


def test_the_watchdog_and_backup_come_before_any_change(tmp_path):
    net, sp, before = mac(tmp_path)

    def fail(*_a):
        assert net.s == before and os.path.exists(sp.backup)
        raise RuntimeError("no watchdog")
    net.watchdog = fail
    with pytest.raises(RuntimeError, match="no watchdog"):
        sp.enable(1)
    assert net.s == before and not net.sets() and not os.path.exists(sp.backup)


def test_cancelled_password_changes_nothing(tmp_path):
    net, sp, before = mac(tmp_path, admin=False, password=False)
    with pytest.raises(RuntimeError, match="did not enter an administrator's password"):
        sp.enable(4321)
    assert net.s == before and len(net.prompts) == 1 and not os.path.exists(sp.backup)


def test_cancelled_password_when_turning_off_keeps_the_backup(tmp_path):
    net, sp, before = mac(tmp_path, admin=False)
    sp.enable(4321)
    net.password = False
    with pytest.raises(RuntimeError, match="could not be put back"):
        sp.disable()
    assert os.path.exists(sp.backup)
    orphan(sp)
    net.password = True
    assert sp.recover() is True and net.s == before


def test_password_proxy_is_refused_before_anything_changes(tmp_path):
    net, sp, before = mac(tmp_path)
    net.s["Wi-Fi"]["secure"] = [True, "corp", 1, 1]
    with pytest.raises(RuntimeError, match="user name and password"):
        sp.enable(4321)
    assert not net.sets() and not os.path.exists(sp.backup)


def test_every_partial_change_is_rolled_back(tmp_path):
    net, sp, before = mac(tmp_path)
    sp.enable(4321)
    todo = net.sets()
    sp.disable()
    for i, bad in enumerate(todo):
        net.calls.clear()
        net.refuse = lambda args, bad=bad: args == bad
        with pytest.raises(RuntimeError, match="did not accept the proxy setting"):
            sp.enable(4321)
        assert net.s == before, i
        assert not os.path.exists(sp.backup)


def test_killed_at_any_moment_is_undone_by_the_next_run(tmp_path):
    """kill -9 after each single command of turning on, and of turning off."""
    class Killed(BaseException):
        pass

    for phase in ("enable", "disable"):
        n = 0
        while True:
            net, sp, before = mac(tmp_path / f"{phase}{n}")
            if phase == "disable":
                sp.enable(4321)
            left = [n]

            def hook(args):
                if args[0].startswith("-set"):
                    if not left[0]:
                        raise Killed
                    left[0] -= 1
            net.hook = hook
            sp_restore = sp._restore
            if phase == "enable":
                sp._restore = lambda data: True         # a killed process rolls nothing back
            try:
                sp.enable(4321) if phase == "enable" else sp.disable()
                break
            except Killed:
                pass
            net.hook, sp._restore = None, sp_restore
            orphan(sp)
            sp.recover()
            assert net.s == before, (phase, n)
            n += 1
        assert n > 5


def test_a_setting_that_does_not_take_is_an_error(tmp_path):
    net, sp, before = mac(tmp_path)
    net.eff = {"HTTPSEnable": "1", "HTTPSProxy": "mdm.example", "HTTPSPort": "80"}
    real = sp._verify
    sp._verify = lambda saved, port: real(saved, port, wait=0)
    with pytest.raises(RuntimeError, match="did not accept the proxy setting"):
        sp.enable(4321)
    assert net.s == before


def test_another_programs_proxy_is_left_alone_but_ours_goes(tmp_path, capsys):
    net, sp, before = mac(tmp_path)
    sp.enable(4321)
    net.s["Wi-Fi"]["web"] = [True, "127.0.0.1", 7890, 0]            # e.g. another proxy app took over half
    net.s["Wi-Fi"]["bypass"] = ["localhost"]
    sp.disable()
    assert net.s["Wi-Fi"]["web"] == [True, "127.0.0.1", 7890, 0]
    assert net.s["Wi-Fi"]["bypass"] == ["localhost"]
    assert not net.s["Wi-Fi"]["secure"][0]                          # never left pointing at us
    assert net.s["Ethernet"] == before["Ethernet"]
    assert "another program changed" in capsys.readouterr().err


def test_exceptions_added_meanwhile_stay(tmp_path):
    net, sp, before = mac(tmp_path)
    sp.enable(4321)
    net.s["Wi-Fi"]["bypass"].append("new.example")
    sp.disable()
    assert net.s["Wi-Fi"]["bypass"] == before["Wi-Fi"]["bypass"] + ["new.example"]


def test_excluded_sites_follow_while_on(tmp_path):
    net, sp, before = mac(tmp_path)
    assert sp.update_override(["a.example"]) is False
    sp.enable(4321)
    assert sp.update_override(["a.example"]) is True
    assert "a.example" in net.s["Wi-Fi"]["bypass"]
    sp.disable()
    assert net.s == before


def test_excluded_sites_never_ask_for_a_password(tmp_path):
    net, sp, _ = mac(tmp_path, admin=False)
    sp.enable(4321)
    assert sp.update_override(["a.example"]) is False and len(net.prompts) == 1


def test_renamed_and_removed_services(tmp_path):
    net, sp, before = mac(tmp_path)
    sp.enable(4321)
    net.s["Office"] = net.s.pop("Ethernet")
    sp.disable()
    assert net.s["Office"] == before["Ethernet"]
    sp.enable(4321)
    del net.s["Office"]
    sp.disable()
    assert net.s["Wi-Fi"] == before["Wi-Fi"] and not os.path.exists(sp.backup)


def test_other_network_location(tmp_path, capsys):
    net, sp, before = mac(tmp_path)
    home = net.s
    sp.enable(4321)
    net.loc, net.s = "Work", {"Wi-Fi": service()}
    net.locations["Work"] = net.s
    sp.disable()
    assert net.s == {"Wi-Fi": service()} and not os.path.exists(sp.backup)
    assert "another network location" in capsys.readouterr().err
    assert sp.recover() is False
    net.loc, net.s = "Automatic", home
    assert sp.recover() is True and net.s == before and not os.path.exists(sp.elsewhere)


def test_nothing_left_over_is_quick_and_silent(tmp_path, capsys):
    net = FakeNet({"Wi-Fi": service()})
    assert maclaunch.turn_off(str(tmp_path / "none"), net) == 0
    assert not [c for c in net.calls if c[0].startswith("-set")] and not net.prompts
    assert maclaunch.turn_off(str(tmp_path / "none"), FakeNet({})) == 0     # no network service at all
    assert MacProxy(str(tmp_path / "none"), None).recover() is False
    assert capsys.readouterr() == ("", "")


def test_reused_pid_is_not_a_running_netpoke(tmp_path):
    net, sp, before = mac(tmp_path)
    sp.enable(4321)
    data = json.load(open(sp.backup))
    data["pid"], data["created"] = os.getppid(), 1              # alive, but started at another time
    json.dump(data, open(sp.backup, "w"))
    assert sp.holder() is None and sp.recover() is True and net.s == before


def test_live_holder_is_respected(tmp_path):
    net, sp, _ = mac(tmp_path)
    sp.enable(4321)
    data = json.load(open(sp.backup))
    data["pid"], data["created"] = os.getppid(), macproxy._created(os.getppid())
    json.dump(data, open(sp.backup, "w"))
    assert sp.holder() == os.getppid() and sp.recover() is False
    with pytest.raises(RuntimeError, match="another netpoke run is using the Mac's proxy setting"):
        sp.enable(1)
    assert maclaunch.turn_off(str(tmp_path / "state"), net) == 1
    sp.disable()                                                # not ours to undo
    assert net.s["Wi-Fi"]["web"][0]


def test_damaged_backup_still_frees_the_mac(tmp_path):
    net, sp, before = mac(tmp_path)
    sp.enable(1)                                                # nothing listens on port 1
    open(sp.backup, "w").write("{")
    assert sp.recover() is True
    assert not any(s["web"][0] or s["secure"][0] for n, s in net.s.items() if n != ODD)
    assert not os.path.exists(sp.backup)


def test_parsing():
    assert macproxy.parse_proxy("Enabled: Yes\nServer: a.b\nPort: 80\nAuthenticated Proxy Enabled: 1\n") == {
        "on": True, "server": "a.b", "port": 80, "login": True}
    assert macproxy.parse_proxy("X is not a recognized network service.\n") is None
    assert macproxy.parse_pac("URL: http://h:1/p.pac\nEnabled: No\n") == {"on": False, "url": "http://h:1/p.pac"}
    assert macproxy.parse_pac("URL: (null)\nEnabled: No\n")["url"] == ""
    assert macproxy.parse_bypass("There aren't any bypass domains set on Wi-Fi.\n") == []
    assert macproxy.parse_effective(
        "<dictionary> {\n  ExceptionsList : <array> {\n    0 : *.local\n  }\n  HTTPSEnable : 1\n"
        "  __SCOPED__ : <dictionary> {\n    en0 : <dictionary> {\n      HTTPSEnable : 0\n    }\n  }\n}\n"
    ) == {"HTTPSEnable": "1"}


def test_password_question_needs_no_applescript_quoting(monkeypatch):
    seen = []
    monkeypatch.setattr(macproxy.subprocess, "run",
                        lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, b""))
    script = shlex.join(["x", ODD])
    macproxy.Net().admin(script, "Why")
    assert seen[0][-2:] == [script, "Why"] and ODD not in " ".join(seen[0][:-2])


# ---------------------------------------------------------------------------- watchdog

def test_real_watchdog_outlives_the_run_and_undoes(tmp_path):
    """A run is killed with SIGKILL, with its whole process group; the watchdog cleans up."""
    fake = tmp_path / "networksetup"
    store = tmp_path / "store.json"
    store.write_text(json.dumps({"Wi-Fi": service()}))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    fake.write_text(f"#!{sys.executable}\nimport sys, json, fcntl\nsys.path[:0] = [{root!r}, {root + '/tests'!r}]\n"
                    "from test_macos import FakeNet\n"
                    f"fh = open({str(store)!r}, 'r+')\nfcntl.flock(fh, fcntl.LOCK_EX)\n"
                    "net = FakeNet(json.load(fh))\nrc, out = net.run(sys.argv[1:])\n"
                    "fh.seek(0); fh.truncate(); json.dump(net.s, fh)\nprint(out, end='')\nsys.exit(rc)\n")
    fake.chmod(0o755)
    # Both processes use the fake: this stand-in for Python starts the watchdog with it.
    code = (f"import sys, time; sys.path.insert(0, {root!r})\nfrom netpoke import macproxy\n"
            f"macproxy.NETWORKSETUP = {str(fake)!r}\nmacproxy.Net.effective = lambda self: {{}}\n"
            f"sys.executable = {str(tmp_path / 'py')!r}\n"
            f"macproxy.MacProxy({str(tmp_path / 'state')!r}).enable(4321)\nprint('on', flush=True)\ntime.sleep(60)\n")
    (tmp_path / "py").write_text(
        f"#!/bin/sh\nshift 2\nexec {sys.executable} -c 'import sys, json; sys.path.insert(0, \"{root}\")\n"
        f"from netpoke import macproxy\nmacproxy.NETWORKSETUP = \"{fake}\"\n"
        "sys.exit(macproxy.watch(int(sys.argv[2]), json.loads(sys.argv[3]), sys.argv[4]))' \"$@\"\n")
    (tmp_path / "py").chmod(0o755)
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True)
    assert p.stdout.readline() == b"on\n"
    assert json.loads(store.read_text())["Wi-Fi"]["web"] == [True, "127.0.0.1", 4321, 0]
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    for _ in range(150):
        if not (tmp_path / "state" / "system-proxy-backup.json").exists():
            break
        time.sleep(0.1)
    assert json.loads(store.read_text()) == {"Wi-Fi": service()}


def test_watchdog_command_starts(tmp_path):
    """The real command line: it says it is ready, and ends when there is nothing to do."""
    p = subprocess.Popen(["sleep", "30"])
    dog = macproxy.Net().watchdog(str(tmp_path), p.pid, macproxy._created(p.pid))
    dog.send_signal(signal.SIGTERM)             # sign-out: it stays until its work is done
    time.sleep(0.3)
    assert dog.poll() is None
    p.kill()
    p.wait()
    assert dog.wait(15) == 0


# ---------------------------------------------------------------------------- run

@pytest.fixture
def link(tmp_path, monkeypatch):
    monkeypatch.setenv("NETPOKE_SESSION_STATUS", str(tmp_path / "status.json"))
    monkeypatch.setenv("NETPOKE_SESSION_STOP", str(tmp_path / "stop"))
    old = {s: signal.getsignal(s) for s in maclaunch._SIGNALS}
    yield lambda: json.load(open(tmp_path / "status.json"))
    for s, h in old.items():
        signal.signal(s, h)


def when(cond, action, timeout=20):
    def go():
        end = time.time() + timeout
        while time.time() < end:
            try:
                if cond():
                    break
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(0.05)
        action()
    threading.Thread(target=go, daemon=True).start()


@pytest.mark.parametrize("how", ["stop file", signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_on_until_stopped(tmp_path, link, how, capsys):
    net, sp, before = mac(tmp_path)
    seen = {}

    def stop():
        seen.update(link(), web=list(net.s["Wi-Fi"]["web"]))
        open(tmp_path / "stop", "w").close() if how == "stop file" else os.kill(os.getpid(), how)
    when(lambda: link()["phase"] == "running", stop)
    assert maclaunch.run([], {}, hold=True, sd=str(tmp_path / "state"), net=net) == 130
    assert seen["web"] == [True, "127.0.0.1", seen["port"], 0] and seen["mode"] == "system"
    assert net.s == before
    assert link()["phase"] == "done" and link()["rc"] == 130
    assert not os.path.exists(os.path.join(link()["run_dir"], ".active"))


def test_a_command_gets_the_proxy_variables_and_no_setting_changes(tmp_path):
    net, sp, before = mac(tmp_path)
    out = tmp_path / "env"
    rc = maclaunch.run(["/bin/sh", "-c", f"echo $https_proxy > {out}; exit 7"], {}, sd=str(tmp_path / "state"),
                       net=net)
    assert rc == 7 and out.read_text().startswith("http://127.0.0.1:") and not net.sets()


def make_app(folder, name, exe=None):
    b = folder / f"{name}.app"
    (b / "Contents" / "MacOS").mkdir(parents=True)
    with open(b / "Contents" / "Info.plist", "wb") as fh:
        plistlib.dump({"CFBundleExecutable": exe or name}, fh)
    (b / "Contents" / "MacOS" / (exe or name)).write_text("")
    return str(b)


@pytest.fixture
def apps(tmp_path, monkeypatch):
    folder = tmp_path / "Applications"
    folder.mkdir()
    monkeypatch.setattr(maclaunch, "APP_DIRS", [str(folder)])
    monkeypatch.setattr(maclaunch, "_which", lambda name: None)     # never a program of this computer
    opened = tmp_path / "opened"
    fake = tmp_path / "open"
    fake.write_text(f"#!{sys.executable}\nimport json, sys\njson.dump(sys.argv[1:], open({str(opened)!r}, 'w'))\n")
    fake.chmod(0o755)
    monkeypatch.setattr(maclaunch, "OPEN", str(fake))
    monkeypatch.setattr(maclaunch.macproc, "processes", lambda: [])
    monkeypatch.setattr(maclaunch.winlaunch.time, "sleep", lambda s, real=time.sleep: real(min(s, 0.05)))
    return folder, lambda: json.loads(opened.read_text())


def test_apps_open_as_the_finder_does(tmp_path, apps):
    folder, opened = apps
    net, sp, before = mac(tmp_path)
    during = []
    net.hook = lambda a: during.append(a) if a[0] == "-setwebproxy" else None
    disc = make_app(folder, "Discord")
    assert maclaunch.run(["discord", "x:1", "--flag"], {}, sd=str(tmp_path / "state"), net=net) == 0
    assert opened() == ["-W", "-a", disc, "x:1", "--args", "--flag"]
    assert during and net.s == before
    chrome = make_app(folder, "Google Chrome")
    net.calls.clear()
    assert maclaunch.run(["chrome"], {}, sd=str(tmp_path / "state"), net=net) == 0
    assert opened()[:4] == ["-W", "-a", chrome, "--args"] and opened()[4].startswith("--proxy-server=socks5://")
    assert not net.sets()


def test_an_open_browser_is_refused_or_restarted(tmp_path, apps, monkeypatch):
    folder, opened = apps
    net, sp, _ = mac(tmp_path)
    chrome = make_app(folder, "Google Chrome")
    procs = [(41, chrome + "/Contents/MacOS/Google Chrome"),
             (42, chrome + "/Contents/Frameworks/F/Helpers/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper")]
    monkeypatch.setattr(maclaunch.macproc, "processes", lambda: procs)
    assert maclaunch.other_instances("google chrome.app") == [41]
    with pytest.raises(SystemExit, match="already open outside netpoke"):
        maclaunch.run(["chrome"], {}, sd=str(tmp_path / "state"), net=net)
    assert os.listdir(tmp_path / "state" / "runs") == []
    monkeypatch.setattr(maclaunch, "quit_app", lambda pid: procs.clear() or True)
    assert maclaunch.run(["chrome"], {}, sd=str(tmp_path / "state"), net=net, restart=True) == 0
    assert "--restore-last-session" in opened()


def test_close_instances_is_polite_first():
    alive, log = [5], []
    assert maclaunch.close_instances("x", find=lambda: list(alive), quit=lambda p: log.append("quit") or True,
                                     term=lambda p: log.append("term") or alive.clear(), sleep=lambda s: None) == []
    assert log == ["quit", "term"]
    alive[:] = [5]
    log.clear()
    assert maclaunch.close_instances("x", find=lambda: list(alive), quit=lambda p: log.append("quit") or True,
                                     term=lambda p: log.append("term"), sleep=lambda s: None, force=False) == [5]
    assert log == ["quit"]


def test_capture_mode_and_paths(tmp_path, apps):
    folder, _ = apps
    assert maclaunch.capture_mode("/Applications/Google Chrome.app") == "flag"
    assert maclaunch.capture_mode("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome") == "flag"
    assert maclaunch.capture_mode("/Applications/Google Chrome.app", force_system=True) == "system"
    assert maclaunch.capture_mode("/Applications/Safari.app/") == "system"
    assert maclaunch.capture_mode("/usr/bin/curl") == "env"
    assert maclaunch.capture_mode("/Applications/Code.app/Contents/Resources/app/bin/code") == "env"
    tool = make_app(folder, "Tool", "main")
    assert maclaunch.program_of(tool) == tool + "/Contents/MacOS/main"
    assert maclaunch.app_of(tool + "/Contents/MacOS/main") == tool
    assert maclaunch.app_of(tool + "/Contents/MacOS/cli") is None
    assert maclaunch.locate("TOOL") == tool and maclaunch.locate(tool) == tool
    assert maclaunch.locate("/no/such.app") is None
    with pytest.raises(SystemExit, match="is not installed where netpoke looks"):
        maclaunch.resolve_cmd(["@steam"])


# ---------------------------------------------------------------------------- sign-in entry, commands

def test_launch_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert maclaunch.launch_agent("restore") is None            # not running from an app: no entry
    monkeypatch.setattr(maclaunch, "app_bundle", lambda: "/Applications/Netpoke.app")
    maclaunch.ensure_restore_agent()
    assert maclaunch.launch_agent_mode() == "restore"
    data = plistlib.load(open(maclaunch.agent_path(), "rb"))
    assert data["ProgramArguments"] == ["/Applications/Netpoke.app/Contents/MacOS/Netpoke", "--restore"]
    assert data["RunAtLoad"] is True and data["Label"] == "io.github.quadius.netpoke"
    assert maclaunch.launch_agent("background") == "background"
    maclaunch.ensure_restore_agent()
    assert maclaunch.launch_agent_mode() == "background"        # never downgraded
    assert maclaunch.launch_agent(None) is None and not os.path.exists(maclaunch.agent_path())


def test_app_bundle(tmp_path, monkeypatch):
    b = make_app(tmp_path, "Netpoke")
    monkeypatch.setattr(maclaunch.sys, "executable", b + "/Contents/Resources/python-arm64/bin/python3")
    assert maclaunch.app_bundle() == b


@pytest.fixture
def on_mac(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "IS_MAC", True)
    monkeypatch.setenv("NETPOKE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("NETPOKE_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("HOME", str(tmp_path))


def test_cli_on_mac(tmp_path, on_mac, monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(maclaunch, "run", lambda cmd, cfg, **kw: ran.append((cmd, kw)) or 0)
    assert cli.main(["off"]) == 0 and cli.main(["--restore"]) == 0
    assert capsys.readouterr().out == ""
    assert cli.main(["on"]) == 0 and ran[-1][1]["hold"]
    assert cli.main(["steam"]) == 0 and ran[-1][0] == ["@steam"] and ran[-1][1]["label"] == "steam"
    assert cli.main(["--restart", "--", "/Applications/X.app"]) == 0 and ran[-1][1]["restart"]
    assert cli.main(["exclude", "Discord.app"]) == 0
    assert json.load(open(tmp_path / "config.json"))["exclude"]["apps"] == [{"exe": "discord.app", "name": "Discord"}]
    assert cli.main(["exclude", "Discord.app", "--remove"]) == 0
    capsys.readouterr()
    cli.main(["help"])
    text = capsys.readouterr().out
    assert "Mac's proxy setting" in text and "Windows" not in text
    with pytest.raises(SystemExit):
        cli.main(["block", "a.example", "--relay"])


def test_paths(monkeypatch):
    monkeypatch.delenv("NETPOKE_STATE", raising=False)
    monkeypatch.delenv("NETPOKE_CONFIG", raising=False)
    assert maclaunch.state_dir().endswith("/Library/Application Support/Netpoke/state")
    assert maclaunch.config_path().endswith("/Library/Application Support/Netpoke/config.json")


def test_doctor_and_report(tmp_path, on_mac, monkeypatch, capsys):
    net, sp, _ = mac(tmp_path)
    cfg = cli.ensure_config(str(tmp_path / "config.json"))
    assert maclaunch.doctor(cfg, net) == 0
    out = capsys.readouterr().out
    assert "proxy.corp:3128" in out and "All set." in out
    monkeypatch.setattr(report, "IS_MAC", True)
    monkeypatch.setattr(macproxy, "Net", lambda: net)
    names = report.personal_names()
    path, _ = report.build(str(tmp_path / "state"), cfg, doctor=lambda: maclaunch.doctor(cfg, net), names=names)
    import zipfile
    facts = json.loads(zipfile.ZipFile(path).read("netpoke-report/system.json"))
    assert facts["proxy_settings"]["Wi-Fi"]["web"]["on"] is False


# ---------------------------------------------------------------------------- never left offline

def _dead_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _own(tmp_path, name, net):
    (tmp_path / name).mkdir()
    return MacProxy(str(tmp_path / name), net)


def _in_force(net, a_port):
    net.eff = {"HTTPSEnable": "1", "HTTPSProxy": "127.0.0.1", "HTTPSPort": str(a_port)}


def test_two_users_one_dead_netpoke_never_restores_the_other(tmp_path):
    net = FakeNet({"Wi-Fi": service()})
    a, b = _own(tmp_path, "a", net), _own(tmp_path, "b", net)
    pa, pb = _dead_port(), _dead_port()
    _in_force(net, pa)
    a.enable(pa)                        # and then its user's Mac session dies with it on
    _in_force(net, pb)
    b.enable(pb)
    b.disable()
    assert net.s["Wi-Fi"]["web"][0] is False and net.s["Wi-Fi"]["secure"][0] is False
    assert net.s["Wi-Fi"]["bypass"] == ["*.local", "169.254/16"]


def test_two_users_a_running_netpoke_is_respected(tmp_path):
    import socket
    net = FakeNet({"Wi-Fi": service()})
    a, b = _own(tmp_path, "a", net), _own(tmp_path, "b", net)
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        _in_force(net, port)
        a.enable(port)
        with pytest.raises(RuntimeError, match="another user"):
            b.enable(_dead_port())
        assert net.s["Wi-Fi"]["web"][:3] == [True, "127.0.0.1", port]
        assert not b.recover(others=True)               # it answers: not a leftover


def test_another_users_leftover_is_switched_off(tmp_path):
    net = FakeNet({"Wi-Fi": service()})
    a, b = _own(tmp_path, "a", net), _own(tmp_path, "b", net)
    port = _dead_port()
    _in_force(net, port)
    a.enable(port)
    assert b.recover(others=True) and net.s["Wi-Fi"]["web"][0] is False


def test_the_users_own_local_proxy_is_not_taken_for_ours(tmp_path):
    net = FakeNet({"Wi-Fi": service(web=[True, "127.0.0.1", _dead_port(), 0])})
    assert not _own(tmp_path, "a", net).recover(others=True)
    assert net.s["Wi-Fi"]["web"][0] is True


def test_another_location_is_put_back_by_the_watchdog(tmp_path):
    home = {"Wi-Fi": service()}
    net = FakeNet(home)
    net.locations["Work"] = {"Wi-Fi": service()}
    sp = _own(tmp_path, "a", net)
    port = _dead_port()
    _in_force(net, port)
    sp.enable(port)
    net.loc, net.s = "Work", net.locations["Work"]
    sp.disable()
    assert home["Wi-Fi"]["web"][0] is True and not sp.leftover()
    t = threading.Thread(target=macproxy._watch_locations, args=(sp, 0.05), daemon=True)
    t.start()
    time.sleep(0.3)
    assert t.is_alive() and home["Wi-Fi"]["web"][0] is True
    MacProxy._leftover_at = float("-inf")
    net.loc, net.s = "Automatic", home
    t.join(10)
    assert not t.is_alive() and home["Wi-Fi"]["web"][0] is False and not os.path.exists(sp.elsewhere)


def test_off_stop_ends_a_run_nobody_shows(tmp_path, monkeypatch):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        net = FakeNet({"Wi-Fi": service()})
        monkeypatch.setattr(MacProxy, "holder", lambda self: p.pid if p.poll() is None else None)
        assert maclaunch.turn_off(str(tmp_path), net) == 1 and p.poll() is None
        assert maclaunch.turn_off(str(tmp_path), net, stop=True) == 0 and p.poll() is not None
    finally:
        p.kill()

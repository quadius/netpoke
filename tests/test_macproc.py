"""Processes and connections on macOS. Most of it runs anywhere, against a stand-in for libproc
that fills the same structures; the last tests ask the real library and run on a Mac only."""
import ctypes
import os
import socket
import ssl
import struct
import subprocess
import sys
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from netpoke import frontproxy, macproc, netid, probe, wintcp  # noqa: E402
from netpoke.exclusions import Exclusions  # noqa: E402
from netpoke.policy import DEFAULTS  # noqa: E402

on_mac = pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_HELPER = ("/Applications/Google Chrome.app/Contents/Frameworks/Google Chrome Framework.framework/Versions/"
                 "140.0/Helpers/Google Chrome Helper.app/Contents/MacOS/Google Chrome Helper")
WEBKIT = ("/System/Library/Frameworks/WebKit.framework/Versions/A/XPCServices/com.apple.WebKit.Networking.xpc/"
          "Contents/MacOS/com.apple.WebKit.Networking")
SAFARI = "/System/Cryptexes/App/System/Applications/Safari.app/Contents/MacOS/Safari"
STEAM = "/Users/me/Library/Application Support/Steam/Steam.AppBundle/Steam/Contents/MacOS/steam_osx"


class FakeLib:
    """procs: {pid: (path, [sockets])}; a socket is (state, local, lport, remote, rport)."""

    def __init__(self, procs, responsible=None):
        self.procs, self.responsible, self.asked = procs, responsible or {}, []

    def proc_listpids(self, kind, uid, buf, size):
        assert kind == macproc.PROC_UID_ONLY and uid == os.getuid()
        if buf is None:
            return (len(self.procs) + 20) * 4
        for i, pid in enumerate(self.procs):
            buf[i] = pid
        return len(self.procs) * 4

    def proc_pidpath(self, pid, buf, size):
        assert size <= 4096
        buf.value = self.procs.get(pid, ("", []))[0].encode()
        return len(buf.value)

    def sysctl(self, mib, n, buf, size, new, newlen):
        assert list(mib)[:2] == [1, 49] and n == 3
        path = getattr(self, "started_as", {}).get(mib[2])
        if path is None:
            return -1
        raw = struct.pack("<i", 1) + path.encode() + b"\0\0\0arg0\0"
        ctypes.memmove(buf, raw, len(raw))
        size._obj.value = len(raw)
        return 0

    def proc_pidinfo(self, pid, flavor, arg, buf, size):
        if pid not in self.procs:
            return 0
        if flavor == macproc.PROC_PIDTBSDINFO:
            buf._obj.pbi_start_tvsec, buf._obj.pbi_start_tvusec = 1700000000, 5
            return size
        self.asked.append(pid)
        fds = [(0, 1)] + [(10 + i, macproc.PROX_FDTYPE_SOCKET) for i in range(len(self.procs[pid][1]))]
        fds = fds[:size // 8]
        for i, (fd, kind) in enumerate(fds):
            buf[i].proc_fd, buf[i].proc_fdtype = fd, kind
        return len(fds) * 8

    def proc_pidfdinfo(self, pid, fd, flavor, ref, size):
        assert flavor == macproc.PROC_PIDFDSOCKETINFO and size == 792
        state, la, lp, ra, rp = self.procs[pid][1][fd - 10]
        psi = ref._obj.psi
        psi.soi_kind = macproc.SOCKINFO_TCP
        t = psi.soi_proto.pri_tcp
        t.tcpsi_state = state
        t.tcpsi_ini.insi_lport, t.tcpsi_ini.insi_fport = socket.htons(lp), socket.htons(rp)
        v4 = ":" not in la
        t.tcpsi_ini.insi_vflag = 1 if v4 else 2
        for field, ip in ((t.tcpsi_ini.insi_laddr, la), (t.tcpsi_ini.insi_faddr, ra)):
            field[:] = bytes(12) + socket.inet_aton(ip) if v4 else socket.inet_pton(socket.AF_INET6, ip)
        return size

    def responsibility_get_pid_responsible_for_pid(self, pid):
        return self.responsible.get(pid, -1)


LO = "127.0.0.1"


@pytest.fixture
def mac(monkeypatch):
    def use(procs, responsible=None):
        lib = FakeLib(procs, responsible)
        monkeypatch.setattr(macproc, "_lib", lambda: lib)
        monkeypatch.setattr(macproc, "_recent", [])
        return lib
    return use


def test_structures_have_apples_layout():
    """Sizes and offsets of <sys/proc_info.h>, as clang lays it out for arm64 and x86_64 macOS."""
    m, size = macproc, ctypes.sizeof
    assert (size(m.proc_bsdinfo), size(m.proc_fdinfo), size(m.socket_fdinfo)) == (136, 8, 792)
    assert (size(m.proc_fileinfo), size(m.vinfo_stat), size(m.socket_info)) == (24, 136, 768)
    assert (size(m.in_sockinfo), size(m.tcp_sockinfo), size(m._soi_proto)) == (80, 120, 528)
    assert m.proc_bsdinfo.pbi_start_tvsec.offset == 120
    assert (m.socket_info.soi_family.offset, m.socket_info.soi_kind.offset,
            m.socket_info.soi_proto.offset) == (160, 232, 240)
    assert (m.in_sockinfo.insi_vflag.offset, m.in_sockinfo.insi_faddr.offset,
            m.in_sockinfo.insi_laddr.offset, m.tcp_sockinfo.tcpsi_state.offset) == (24, 32, 48, 80)


@pytest.mark.parametrize("path,key,bundle", [
    (CHROME, "google chrome.app", "/Applications/Google Chrome.app"),
    (CHROME_HELPER, "google chrome.app", "/Applications/Google Chrome.app"),
    ("/Applications/Google Chrome.app/", "google chrome.app", "/Applications/Google Chrome.app"),
    (SAFARI, "safari.app", "/System/Cryptexes/App/System/Applications/Safari.app"),
    (STEAM, "steam.app", "/Users/me/Library/Application Support/Steam/Steam.AppBundle/Steam"),
    (WEBKIT, "com.apple.webkit.networking", None), ("/usr/bin/Curl", "curl", None), ("", "", None),
    ("/Applications/Cafe\u0301.app/x", "caf\u00e9.app", "/Applications/Cafe\u0301.app")])
def test_names(path, key, bundle):
    assert (macproc.app_key(path), macproc.bundle_path(path)) == (key, bundle)


def test_processes(mac):
    lib = mac({7: (CHROME, []), 8: ("", []), 9: ("/usr/bin/curl", [])}, {9: 7})
    lib.started_as = {8: "/Applications/Updated.app/Contents/MacOS/Updated"}
    assert macproc.processes() == [(7, CHROME), (8, lib.started_as[8]), (9, "/usr/bin/curl")]
    assert macproc.process_created(7) == 1700000000 * 1_000_000 + 5
    assert macproc.process_created(99) is None and macproc.process_path(99) == ""
    assert macproc.responsible_pid(9) == 7 and macproc.responsible_pid(7) == 7


def test_nothing_breaks_without_the_library(monkeypatch):
    monkeypatch.setattr(macproc, "_lib", lambda: object())
    monkeypatch.setattr(macproc, "_run", lambda *a: "")
    assert macproc.process_path(1) == "" and macproc.process_created(1) is None
    assert macproc.processes() == [] and macproc.responsible_pid(5) == 5
    assert macproc.client_pid(1, 2) is None


def test_client_pid(mac, monkeypatch):
    monkeypatch.setattr(macproc, "_run", lambda *a: pytest.fail("lsof was asked"))
    me, listener = os.getpid(), (1, LO, 8899, "0.0.0.0", 0)
    lib = mac({me: ("/python3", [listener, (4, LO, 8899, LO, 50001), (4, LO, 8899, LO, 50009)]),
               20: ("/a", [(4, "10.0.0.2", 50001, "1.2.3.4", 443), (4, "10.0.0.2", 50001, "1.2.3.4", 8899)]),
               21: (CHROME_HELPER, [(4, LO, 50000 + i, LO, 8899) for i in (2, 1)]),
               22: ("/b", [(4, LO, 8899, LO, 50001)])})
    assert macproc.client_pid(50001, 8899) == 21
    lib.asked.clear()
    assert macproc.client_pid(50002, 8899) == 21 and lib.asked == [21]      # looked at first now
    assert macproc.client_pid(50009, 8899) is None                          # another user's process


def test_client_pid_finds_a_program_with_many_files(mac):
    socks = [(4, "10.0.0.2", 1000 + i, "1.2.3.4", 443) for i in range(3000)]
    mac({5: ("/a", socks + [(4, LO, 50001, LO, 8899)])})
    assert macproc.client_pid(50001, 8899) == 5


def test_lsof_when_libproc_shows_nothing(mac, monkeypatch):
    mac({})
    out = "p300\nf12\nn127.0.0.1:8899->127.0.0.1:50001\np412\nf3\nn127.0.0.1:50001->127.0.0.1:8899\n"
    monkeypatch.setattr(macproc, "_run", lambda cmd: out if cmd[0] == "/usr/sbin/lsof" else "")
    assert macproc.client_pid(50001, 8899) == 412


def test_excluded_client(mac):
    def sock(port):
        return [(4, LO, port, LO, 8899)]
    mac({1: (SAFARI, []), 2: (WEBKIT, sock(50002)), 3: (CHROME_HELPER, sock(50003)), 4: ("/usr/bin/curl", sock(50004)),
         5: ("/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal", [])}, {2: 1, 4: 5, 3: 5})
    ex = Exclusions({"apps": [{"exe": "safari.app", "name": "Safari"}, {"exe": "terminal.app", "name": "Terminal"}]})
    assert macproc.excluded_client(50002, 8899, ex) == "Safari"
    assert macproc.excluded_client(50003, 8899, ex) is None
    assert macproc.excluded_client(50004, 8899, ex) is None             # curl is not Terminal
    ex = Exclusions({"apps": [{"exe": "google chrome.app", "name": "Chrome"}, "curl"]})
    assert macproc.excluded_client(50003, 8899, ex) == "Chrome"
    assert macproc.excluded_client(50004, 8899, ex) == "curl"
    assert macproc.excluded_client(50002, 8899, ex) is None


def test_connections_file(mac, tmp_path):
    f = tmp_path / "connections.txt"
    lib = mac({os.getpid(): ("/python3", [(4, "10.0.0.2", 1, "1.1.1.1", 443)]),
               2: (WEBKIT, [(4, "10.0.0.2", 50002, "9.9.9.9", 443), (4, "2001:db8::2", 5, "2606:4700::1", 443)]),
               3: ("/x/tor", [(4, "10.0.0.2", 7, "5.5.5.5", 443)]),
               6: (CHROME, [(4, LO, 50003, LO, 8899), (10, "10.0.0.2", 8, "8.8.8.8", 443), (2, "10.0.0.2", 9, "8.8.4.4", 443)]),
               1: (SAFARI, [])}, {2: 1})
    snap = macproc.ConnSnapshot(str(f), also=(3,))
    snap.poll()
    assert lib.asked.count(6) == 1                              # one walk for both families
    snap.poll()
    assert wintcp.summarize(f) == {"safari.app": 2, "google chrome.app": 1}
    text = f.read_text()
    assert "safari.app (2)  2606:4700::1:443  ESTABLISHED  v6" in text and "8.8.4.4:443  SYN_SENT  v4" in text


def test_gateway(monkeypatch):
    out = ("   route to: default\ndestination: default\n       mask: default\n    gateway: 192.168.1.1\n"
           "  interface: en0\n")
    assert macproc.gateway(lambda cmd: out) == "192.168.1.1"
    assert macproc.gateway(lambda cmd: "  interface: utun4\n") == ""
    monkeypatch.setattr(netid.sys, "platform", "darwin")
    monkeypatch.setattr(macproc, "_run", lambda cmd: out)
    assert netid._gateway() == "192.168.1.1"


@pytest.mark.skipif(sys.platform == "win32", reason="no resource module on Windows")
def test_file_limit():
    code = ("import resource, sys; sys.path.insert(0, sys.argv[1])\n"
            "from netpoke.macproc import raise_file_limit\n"
            "_, hard = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (128, hard)); raise_file_limit(1024)\n"
            "print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])")
    assert int(subprocess.check_output([sys.executable, "-c", code, ROOT])) == 1024


def test_the_front_proxy_on_a_mac(mac, monkeypatch, tmp_path):
    """The excluded program is asked for here, and a failed accept does not end the proxy."""
    monkeypatch.setattr(frontproxy, "IS_MAC", True)
    monkeypatch.setattr(macproc, "raise_file_limit", lambda: None)
    px = frontproxy.FrontProxy({**DEFAULTS, "prewarm_enabled": False,
                                "exclude": {"apps": [{"exe": "safari.app", "name": "Safari"}]}}, str(tmp_path))
    asked, got = [], threading.Event()
    monkeypatch.setattr(macproc, "excluded_client", lambda *a: asked.append(a) or "Safari")
    monkeypatch.setattr(px, "handle", lambda c: (px.client_program(c), c.close(), got.set()))
    real, fails = socket.socket.accept, [OSError(24, "Too many open files"), OSError(53, "aborted")]

    def accept(s):
        if fails:
            raise fails.pop()
        return real(s)
    monkeypatch.setattr(socket.socket, "accept", accept)
    port = px.start()
    with socket.create_connection((LO, port), timeout=5) as c:
        assert got.wait(5) and not fails
        assert asked == [(c.getsockname()[1], port, px.exclusions)]
    px.stop()


def test_public_roots(monkeypatch, tmp_path):
    """On a Mac every list of roots counts, and a certificate OpenSSL refuses spoils nothing."""
    ders = ssl.create_default_context().get_ca_certs(True)
    if len(ders) < 3:
        pytest.skip("this system has no list of roots to copy")
    pem = [ssl.DER_cert_to_PEM_cert(d) for d in ders[:3]]
    one, two = tmp_path / "one.pem", tmp_path / "two.pem"
    one.write_text("# a comment\n" + pem[1] + pem[0])
    two.write_text(pem[2] + "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
    bare = lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)      # noqa: E731
    monkeypatch.setattr(ssl, "create_default_context", bare)
    monkeypatch.setattr(probe, "MAC_ROOTS", (str(one), str(tmp_path / "none"), str(two)))
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, pem[0].encode()))
    probe._mac_roots.cache_clear()
    try:
        monkeypatch.setattr(probe.sys, "platform", "darwin")
        assert probe.public_context().cert_store_stats()["x509_ca"] == 3
        monkeypatch.setattr(probe.sys, "platform", "linux")
        assert probe.public_context().cert_store_stats()["x509_ca"] == 0
    finally:
        probe._mac_roots.cache_clear()


# ---------------------------------------------------------------- the real library

@on_mac
def test_real_processes():
    child = subprocess.Popen(["/bin/sleep", "30"])
    try:
        assert macproc.process_path(child.pid) == "/bin/sleep"
        assert macproc._started_as(macproc._lib(), child.pid) == "/bin/sleep"
        assert (child.pid, "/bin/sleep") in macproc.processes()
        a, b = macproc.process_created(os.getpid()), macproc.process_created(child.pid)
        assert 0 < a <= b
        assert macproc.responsible_pid(child.pid) > 0
        assert hasattr(macproc._lib(), "responsibility_get_pid_responsible_for_pid")
    finally:
        child.kill()
        child.wait()
    assert macproc.process_created(child.pid) is None


@on_mac
def test_real_client(monkeypatch):
    srv = socket.create_server((LO, 0))
    port = srv.getsockname()[1]
    child = subprocess.Popen([sys.executable, "-c", "import socket, sys, time\n"
                              f"s = socket.create_connection(('{LO}', {port})); time.sleep(30)"])
    try:
        c, (_, client_port) = srv.accept()
        assert macproc._lsof_client(client_port, port) == child.pid
        monkeypatch.setattr(macproc, "_lsof_client", lambda *a: pytest.fail("libproc found nothing"))
        assert macproc.client_pid(client_port, port) == child.pid
        rows = macproc.tcp_rows()[wintcp.AF_INET]
        assert (5, LO, client_port, LO, port, child.pid) in rows
        assert (5, LO, port, LO, client_port, os.getpid()) in rows
        assert any(r[0] == 2 and r[2] == port and r[5] == os.getpid() for r in rows)
        c.close()
    finally:
        child.kill()
        child.wait()
        srv.close()


@on_mac
def test_real_roots_and_limits():
    assert os.path.exists(probe.MAC_ROOTS[0]) and len(probe._mac_roots()) > 100
    subjects = str(probe.public_context().get_ca_certs())
    assert "SSL.com TLS ECC Root CA 2022" in subjects           # example.com's, not in cert.pem
    macproc.raise_file_limit()
    import resource
    assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] >= 1024
